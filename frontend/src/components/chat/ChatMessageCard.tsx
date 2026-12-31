import { revertLabel } from './chatHelpers';
import type { RevertSummary } from '@/types/canvas';
import { agentErrorText, hasRetainedWork } from '@/lib/agentFeedback';
import { historicalStepSummary, recordedSpend } from './chatHelpers';
import { useCopy } from '@/lib/localeText';
import { memo, useEffect, useState } from 'react';
import {
  AlertCircle,
  Archive,
  ArrowRight,
  Brain,
  Check,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  Clock,
  Coins,
  Copy,
  ExternalLink,
  FileText,
  Globe,
  Layers,
  Loader2,
  MessageSquare,
  MoreHorizontal,
  Palette,
  Plug,
  RotateCcw,
  Settings,
  SmilePlus,
  SquareDashedMousePointer,
  Undo2,
} from 'lucide-react';
import {
  buildChangesetSummaryParts,
  generationOutcomeParts,
  formatCostCny,
  formatHm,
  getModalityIcon,
  MODALITY_ICONS,
  parseIsoTimestamp,
  QUICK_REACTIONS,
  RelativeMessageTime,
  stripAnnotationBreakdown,
} from '@/components/chat/chatHelpers';
import { cleanCompactedSummaryText } from '@/components/chat/ContextMeter';
import { CandidateComparisonCard } from '@/components/chat/CandidateComparisonCard';
import { CreativeSpecsCard } from '@/components/chat/CreativeSpecsCard';
import { DeliverablesShowcaseCard } from '@/components/chat/DeliverablesShowcaseCard';
import { ClientActionButtons } from '@/components/chat/TaskProgressPanel';
import { AssistantReplyBody } from '@/components/common/AssistantReplyBody';
import { LumenLogo } from '@/components/common/LumenLogo';
import { MediaThumbPreview } from '@/components/common/MediaThumbPreview';
import { usePresence } from '@/hooks/usePresence';
import { LAYERS } from '@/lib/layers';
import { useCanvasStore } from '@/store/useCanvasStore';
import {
  type QueuedSteerItem,
  type SettingsSection,
  useRuntimeStore,
} from '@/store/useRuntimeStore';
import type {
  AgentClientAction,
  LumenNode,
  MessageAttachmentItem,
  ReceptionMessage,
  SelectedStyleRef,
} from '@/types/canvas';

function RevertNotice({ summary }: { summary?: RevertSummary }) {
  if (!summary?.skipped) return <span>{revertLabel(summary)}</span>;
  return <details className="max-w-full break-words text-xs text-fg-muted">
    <summary className="cursor-pointer text-warn">{revertLabel(summary)}</summary>
    {summary.retained.map((r, i) => <p key={i}>{r.title || r.node_id} · {r.reason}</p>)}
    {summary.skipped > summary.retained.length && <p>另有 {summary.skipped - summary.retained.length} 项保留</p>}
  </details>;
}

export interface SendPromptOptions {
  retryOf?: string;
  retryOfRunId?: string;
  focusedNodeIds?: string[];
  attachments?: MessageAttachmentItem[];
  pointAnchor?: { x: number; y: number } | null;
  rawAnnotations?: Record<string, unknown>[];
  characterIds?: string[];
  turnBinding?: import('@/types/canvas').TurnBinding;
  styleRefs?: SelectedStyleRef[];
  styleCardIds?: string[];
  styleTitles?: string[];
  commentIds?: string[];
}

function RunSpend({ message }: { message: ReceptionMessage }) {
  const copy = useCopy();
  const messages = useRuntimeStore(s => s.activeComposerThreadId ? s.messagesByThread[s.activeComposerThreadId] : undefined);
  const history = messages && recordedSpend(messages, message);
  const amount = message.costCny;
  if (amount == null) return null;
  const pending = message.costBasis === 'pending' || message.generationOutcomes?.pending;
  const basis = pending ? copy('结算中', '結算中', 'Pending')
    : message.hasUnpriced || message.costBasis === 'unpriced' ? copy('部分计价', '部分計價', 'Partial')
    : message.costBasis === 'exact_usage' ? copy('已核算', '已核算', 'Reconciled') : copy('预估', '預估', 'Estimate');
  return (
    <span className="flex flex-wrap gap-x-2 text-[11px] tabular-nums text-fg-muted">
      <span>{copy('本次', '本次', 'Run')} · {basis} {amount || !pending ? '¥' + amount.toFixed(6) : ''}</span>
      {history && <span title={copy('仅统计已加载的记录，部分费用可能尚未结算', '僅統計已載入的紀錄，部分費用可能尚未結算', 'Loaded records only. Some charges may be pending.')}>
        {copy('对话已载入记录合计', '對話已載入紀錄合計', 'Loaded conversation total')} ({history.count}) ¥{formatCostCny(history.total)}
      </span>}
    </span>
  );
}

export interface ChatMessageCardProps {
  message: ReceptionMessage;
  prevMessage: ReceptionMessage | null;
  nextMessage?: ReceptionMessage | null;
  isLastMessage: boolean;
  showLiveStreamCard: boolean;
  readOnly?: boolean;
  nodesById: Map<string, LumenNode>;
  nodesByTitle: Map<string, LumenNode>;
  copiedId: string | null;
  summaryOpen: boolean;
  reactions: string[];
  reactionPickerOpen: boolean;
  moreMenuOpen: boolean;
  isRunBusy: boolean;
  isThisRunActive: boolean;
  isReverting: boolean;
  downloadingActionKey: string | null;
  onToggleSummary: (msgId: string) => void;
  onFocusNode: (nodeId: string) => void;
  onPreviewNode: (nodeId: string) => void;
  onCopyText: (id: string, textToCopy: string) => void;
  onToggleReaction: (msgId: string, emoji: string) => void;
  onToggleReactionPicker: (msgId: string) => void;
  onToggleMoreMenu: (msgId: string) => void;
  onCloseMoreMenu: () => void;
  onSaveAsTextNode: (content: string) => void;
  onSendPrompt: (
    text: string,
    explicitNodeIds?: string[],
    opts?: SendPromptOptions,
  ) => Promise<boolean | void> | boolean | void;
  onRevertRun: (runId: string) => void;
  onOpenSettings: (section: SettingsSection) => void;
  onClientAction: (act: AgentClientAction, key: string) => void;
  onRecallSteer?: (steer: QueuedSteerItem) => void;
}

export const ChatMessageCard = memo(function ChatMessageCard({
  message: m,
  prevMessage,
  nextMessage,
  isLastMessage,
  showLiveStreamCard,
  readOnly = false,
  nodesById,
  nodesByTitle,
  copiedId,
  summaryOpen,
  reactions,
  reactionPickerOpen,
  moreMenuOpen,
  isRunBusy,
  isThisRunActive,
  isReverting,
  downloadingActionKey,
  onToggleSummary,
  onFocusNode,
  onPreviewNode,
  onCopyText,
  onToggleReaction,
  onToggleReactionPicker,
  onToggleMoreMenu,
  onCloseMoreMenu,
  onSaveAsTextNode,
  onSendPrompt,
  onRevertRun,
  onOpenSettings,
  onClientAction,
  onRecallSteer,
}: ChatMessageCardProps) {
  const [compactionOpen, setCompactionOpen] = useState(false);
  const copy = useCopy();
  const queuedSteer = useRuntimeStore((s) =>
    m.role === 'user' ? (s.queuedSteers.find((qs) => qs.id === m.id) ?? null) : null,
  );
  const canExpandProcess =
    m.role === 'assistant' &&
    !m.isError &&
    Boolean(
      (m.steps && m.steps.length > 0) ||
        (m.reasoning && m.reasoning.trim()) ||
        (typeof m.costCny === 'number' && m.costCny > 0 && m.costBreakdown),
    );
  const summaryPresence = usePresence(canExpandProcess && summaryOpen, 190);

  useEffect(() => {
    const rawAnns = m.rawAnnotations;
    if (!rawAnns || rawAnns.length === 0) return;
    return () => {
      const store = useRuntimeStore.getState();
      if (store.hoveredAnnotations === rawAnns) {
        store.setHoveredAnnotations(null);
      }
    };
  }, [m.rawAnnotations]);

  const curMs = parseIsoTimestamp(m.createdAt)?.getTime() ?? NaN;
  const prevMs = prevMessage ? (parseIsoTimestamp(prevMessage.createdAt)?.getTime() ?? NaN) : NaN;
  const showTimeSep =
    !prevMessage ||
    (Number.isFinite(curMs) && Number.isFinite(prevMs) && Math.abs(curMs - prevMs) > 5 * 60 * 1000);
  const hm = formatHm(m.createdAt);

  if (m.role === 'system_stopped') {
    if (m.changesetSummary?.total || m.costCny != null || m.generationOutcomes || m.reverted) {
      const retained = (m.selectedNodeIds ?? []).filter((id) => nodesById.has(id));
      return (
        <section className="my-2 rounded-xl border border-line bg-panel p-3 text-xs leading-5 text-fg-muted">
          <p>停止时 · {m.content}</p>
          <p>{buildChangesetSummaryParts(m.changesetSummary, false).join(' · ')}</p>
          {m.generationOutcomes && <p>最新结果 · {generationOutcomeParts(m.generationOutcomes).join(' · ')}</p>}
          <RunSpend message={m} />
          <div className="mt-1 flex flex-wrap items-center gap-2">
            {retained.map((id) => <button key={id} type="button" className="text-accent"
              onClick={() => onFocusNode(id)}>{nodesById.get(id)?.data.title || '查看节点'}</button>)}
            {m.reverted ? <RevertNotice summary={m.revertSummary} /> : !readOnly && m.runId && Boolean(m.changesetSummary?.total) && (
              <button type="button" className="text-accent disabled:opacity-50"
                disabled={isReverting || isRunBusy || isThisRunActive}
                onClick={() => onRevertRun(m.runId!)}>撤销本轮改动</button>
            )}
          </div>
        </section>
      );
    }
    return (
      <div className="flex items-center gap-3 py-1 select-none">
        <div className="h-px flex-1 bg-line" />
        <span className="text-[12px] text-fg-faint">{m.content}</span>
        <div className="h-px flex-1 bg-line" />
      </div>
    );
  }

  if (m.role === 'system_compacted') {
    const rawSummary = m.compactionMeta?.summary ?? '';
    const cleanedSummary = rawSummary ? cleanCompactedSummaryText(rawSummary) : '';
    const hasSummary = cleanedSummary.length > 0;

    return (
      <div className="lumen-anim-msg py-1">
        <div className="flex items-center gap-2.5">
          <div className="h-px flex-1 bg-line" />
          <button
            type="button"
            disabled={!hasSummary}
            onClick={() => {
              if (hasSummary) setCompactionOpen((v) => !v);
            }}
            className={`group/cmp inline-flex max-w-[90%] items-center gap-1.5 rounded-[6px] border border-line bg-control px-2.5 py-1 text-[12px] text-fg-muted transition-colors ${
              hasSummary
                ? 'hover:border-line-strong hover:text-fg cursor-pointer'
                : 'cursor-default'
            }`}
          >
            <Archive className="h-3.5 w-3.5 shrink-0 text-accent" strokeWidth={1.75} />
            <span className="truncate">{m.content}</span>
            {hasSummary &&
              (compactionOpen ? (
                <ChevronDown className="h-3.5 w-3.5 shrink-0 opacity-70" strokeWidth={1.75} />
              ) : (
                <ChevronRight
                  className="h-3.5 w-3.5 shrink-0 opacity-70 transition-transform group-hover/cmp:translate-x-0.5"
                  strokeWidth={1.75}
                />
              ))}
          </button>
          <div className="h-px flex-1 bg-line" />
        </div>

        {hasSummary && compactionOpen && (
          <div className="mt-2 rounded-[12px] border border-line bg-panel p-3 shadow-lm-sm">
            {m.compactionMeta?.compactedCount ? (
              <div className="mb-1.5 font-mono text-[11px] text-fg-faint tabular-nums">
                第 {m.compactionMeta.compactedCount} 次归档
              </div>
            ) : null}
            <div className="max-h-60 overflow-y-auto pr-1 text-[12px] leading-relaxed whitespace-pre-wrap text-fg-muted">
              <AssistantReplyBody
                text={cleanedSummary}
                nodesByTitle={nodesByTitle}
                nodesById={nodesById}
                onFocusNode={onFocusNode}
                {...(m.entityLinks ? { entityLinks: m.entityLinks } : {})}
                compact
              />
            </div>
          </div>
        )}
      </div>
    );
  }

  if (m.role === 'user') {
    const { cleanText, inferredMarks } = stripAnnotationBreakdown(m);
    const refNodes = (m.selectedNodeIds ?? [])
      .map((nid) => nodesById.get(nid))
      .filter((x): x is LumenNode => Boolean(x));
    const renderedRefIds = new Set(refNodes.map((n) => n.id));
    const fallbackAttachments = (m.attachments ?? []).filter(
      (att) => !att.node_id || !renderedRefIds.has(att.node_id),
    );

    return (
      <div className="lumen-anim-msg space-y-1.5">
        {m.retryHistory?.length ? <details className="text-xs text-fg-muted">
          <summary className="cursor-pointer">已重试 · {m.retryHistory.length} 次历史尝试</summary>
          {m.retryHistory.map((reason, i) => <p key={i}>{reason}</p>)}
        </details> : null}
        {showTimeSep && hm && (
          <div className="pb-1 text-center text-[12px] text-fg-faint select-none tabular-nums">
            {hm}
          </div>
        )}

        <div className="group/umsg flex flex-col items-end">
          <div
            className={`flex max-w-[86%] flex-col items-start gap-2 rounded-[12px] rounded-br-[4px] border px-3 py-2 text-fg transition-colors ${
              queuedSteer
                ? 'border-dashed border-accent/45 bg-accent-soft/20'
                : 'border-line bg-control'
            }`}
          >
            {(refNodes.length > 0 || fallbackAttachments.length > 0) && (
              <div className="flex flex-wrap gap-1.5">
                {refNodes.map((rn) => {
                  if (rn.type === 'groupNode') {
                    return (
                      <button
                        key={rn.id}
                        type="button"
                        title={`定位到分组：${rn.data.title}`}
                        onClick={() => onFocusNode(rn.id)}
                        className="flex h-14 w-14 flex-col items-center justify-center gap-1 overflow-hidden rounded-[8px] border border-line bg-panel px-1 text-[11px] text-fg-muted transition-colors hover:border-line-strong hover:text-fg cursor-pointer"
                      >
                        <Layers className="h-4 w-4 text-fg-muted" strokeWidth={1.75} />
                        <span className="max-w-full truncate">{rn.data.title}</span>
                      </button>
                    );
                  }
                  const mediaUrl = rn.data.output?.url || '';
                  const rawThumb = rn.data.output?.thumbnail_url || '';
                  const previewUrl =
                    rn.data.modality === 'video'
                      ? mediaUrl || rawThumb
                      : rawThumb || mediaUrl;
                  const videoPoster =
                    rn.data.modality === 'video' && rawThumb && rawThumb !== mediaUrl
                      ? rawThumb
                      : undefined;
                  const RIcon = getModalityIcon(rn.data.modality);
                  const hasImg =
                    (rn.data.modality === 'image' || rn.data.modality === 'video') &&
                    Boolean(previewUrl);
                  return (
                    <button
                      key={rn.id}
                      type="button"
                      title={`定位到节点：${rn.data.title}`}
                      onClick={() => onFocusNode(rn.id)}
                      className="relative flex h-14 w-14 items-center justify-center overflow-hidden rounded-[8px] border border-line bg-panel transition-colors hover:border-line-strong cursor-pointer"
                    >
                      {hasImg ? (
                        <MediaThumbPreview
                          url={previewUrl}
                          poster={videoPoster}
                          modality={rn.data.modality}
                          alt={rn.data.title}
                          className="h-full w-full object-cover"
                        />
                      ) : (
                        <RIcon className="h-4 w-4 text-fg-muted" strokeWidth={1.75} />
                      )}
                    </button>
                  );
                })}
                {fallbackAttachments.map((att, aIdx) => {
                  const rawAttUrl = att.url || '';
                  const rawAttThumb = att.thumbnail_url || '';
                  const mime = (att.mime_type || '').toLowerCase();
                  const attModality = mime.startsWith('video/')
                    ? 'video'
                    : mime.startsWith('image/')
                      ? 'image'
                      : undefined;
                  const previewUrl =
                    attModality === 'video'
                      ? rawAttUrl || rawAttThumb
                      : rawAttThumb || rawAttUrl;
                  const videoPoster =
                    attModality === 'video' && rawAttThumb && rawAttThumb !== rawAttUrl
                      ? rawAttThumb
                      : undefined;
                  const isVisual =
                    Boolean(previewUrl) &&
                    (mime.startsWith('image/') ||
                      mime.startsWith('video/') ||
                      (!mime && Boolean(previewUrl)));
                  const AttIcon = mime.startsWith('video/')
                    ? MODALITY_ICONS.video
                    : mime.startsWith('audio/')
                      ? MODALITY_ICONS.audio
                      : mime.startsWith('image/')
                        ? MODALITY_ICONS.image
                        : FileText;
                  return (
                    <div
                      key={att.id || `${att.name ?? 'att'}_${aIdx}`}
                      title={att.name || '已上传附件'}
                      className="flex h-14 w-14 flex-col items-center justify-center gap-1 overflow-hidden rounded-[8px] border border-line bg-panel px-1 text-[11px] text-fg-muted"
                    >
                      {isVisual ? (
                        <MediaThumbPreview
                          url={previewUrl}
                          poster={videoPoster}
                          modality={attModality}
                          alt={att.name || '附件'}
                          className="h-full w-full object-cover"
                        />
                      ) : (
                        <>
                          <AttIcon className="h-4 w-4 shrink-0 text-fg-muted" strokeWidth={1.75} />
                          {att.name && (
                            <span className="max-w-full truncate">{att.name}</span>
                          )}
                        </>
                      )}
                    </div>
                  );
                })}
              </div>
            )}

            <div className="text-[13px] leading-relaxed whitespace-pre-wrap break-words text-fg">
              {cleanText}
            </div>

            {(inferredMarks > 0 ||
              (m.styleTitles && m.styleTitles.length > 0) ||
              (m.commentIds && m.commentIds.length > 0)) && (
              <div className="flex flex-wrap items-center gap-1.5">
                {m.styleTitles?.map((stTitle, stIdx) => (
                  <span
                    key={`${m.id}_style_${stIdx}`}
                    title={`本轮风格/媒介参考：${stTitle}`}
                    className="inline-flex items-center gap-1 rounded-[6px] border border-accent/25 bg-accent-soft/60 px-2 py-0.5 text-[11px] font-medium text-accent"
                  >
                    <Palette className="h-3 w-3 shrink-0" strokeWidth={1.75} />
                    <span className="max-w-[168px] truncate">{stTitle}</span>
                  </span>
                ))}
                {inferredMarks > 0 && (
                  <span
                    onMouseEnter={() => {
                      if (m.rawAnnotations && m.rawAnnotations.length > 0) {
                        useRuntimeStore.getState().setHoveredAnnotations(m.rawAnnotations);
                      }
                    }}
                    onMouseLeave={() => {
                      if (m.rawAnnotations && m.rawAnnotations.length > 0) {
                        useRuntimeStore.getState().setHoveredAnnotations(null);
                      }
                    }}
                    title={
                      m.rawAnnotations && m.rawAnnotations.length > 0
                        ? '悬停可在画布上重放本次批注位置'
                        : undefined
                    }
                    className={`inline-flex items-center gap-1.5 rounded-[6px] border border-line bg-panel px-2 py-0.5 text-[11px] font-medium text-fg-muted tabular-nums ${
                      m.rawAnnotations && m.rawAnnotations.length > 0
                        ? 'transition-colors hover:border-accent/45 hover:text-fg'
                        : ''
                    }`}
                  >
                    <SquareDashedMousePointer className="h-3 w-3 text-accent" strokeWidth={1.75} />
                    <span>{inferredMarks} 处标记</span>
                  </span>
                )}
                {m.commentIds && m.commentIds.length > 0 && (
                  <button
                    type="button"
                    onClick={() => {
                      const focusNid =
                        m.commentIds?.length === 1
                          ? (useCanvasStore
                              .getState()
                              .canvasSettings.comments?.find((c) => c.id === m.commentIds?.[0])
                              ?.node_id ?? null)
                          : null;
                      useRuntimeStore.getState().openCommentsModal(true, focusNid);
                    }}
                    title="打开审片批注面板查看详情与回写状态"
                    className="inline-flex items-center gap-1.5 rounded-[6px] border border-line bg-panel px-2 py-0.5 text-[11px] font-medium text-fg-muted tabular-nums transition-colors hover:border-accent/45 hover:text-fg cursor-pointer"
                  >
                    <MessageSquare className="h-3 w-3 text-accent" strokeWidth={1.75} />
                    <span>
                      {m.commentIds.length === 1
                        ? '审片评论'
                        : `${m.commentIds.length} 条审片评论`}
                    </span>
                  </button>
                )}
              </div>
            )}
            {queuedSteer && (
              <div className="flex w-full flex-wrap items-center justify-between gap-2 border-t border-accent/20 pt-1.5">
                <span className="inline-flex items-center gap-1.5 rounded-full border border-accent/30 bg-accent-soft/75 px-2.5 py-0.5 text-[11px] font-medium text-accent">
                  <Clock className="h-3 w-3 shrink-0" strokeWidth={1.85} />
                  <span>排队中 · 待当前步完成后采纳</span>
                </span>
                {!readOnly && onRecallSteer && (
                  <button
                    type="button"
                    onClick={() => onRecallSteer(queuedSteer)}
                    className="inline-flex items-center gap-1 rounded-[6px] px-1.5 py-0.5 text-[11px] font-medium text-fg-muted transition-colors hover:bg-hover hover:text-fg cursor-pointer"
                  >
                    <Undo2 className="h-3 w-3 shrink-0" strokeWidth={1.75} />
                    <span>撤回编辑</span>
                  </button>
                )}
              </div>
            )}
          </div>

          <div className="mt-1 flex items-center justify-end gap-1 pr-0.5 text-fg-faint opacity-0 transition-opacity duration-150 group-hover/umsg:opacity-100 focus-within:opacity-100">
            <RelativeMessageTime iso={m.createdAt} />
            <button
              type="button"
              onClick={() => onCopyText(m.id, cleanText)}
              title="复制"
              className="rounded-[6px] p-1 text-fg-faint transition-colors hover:bg-control hover:text-fg cursor-pointer"
            >
              {copiedId === m.id ? (
                <Check className="h-3.5 w-3.5 text-ok" strokeWidth={2} />
              ) : (
                <Copy className="h-3.5 w-3.5" strokeWidth={1.75} />
              )}
            </button>
          </div>
        </div>
      </div>
    );
  }

  if (m.isError) {
    const errCode = (m.errorCode ?? '').toLowerCase();
    const isBudgetErr = errCode === 'budget_exceeded' || m.content.includes('预算上限');
    const isBalanceErr =
      !isBudgetErr &&
      (errCode === '402' ||
        errCode === 'insufficient_balance' ||
        errCode === 'deepseek_402' ||
        m.content.includes('余额不足'));
    const needsKeyConfig =
      !isBalanceErr &&
      !isBudgetErr &&
      (errCode === '401' ||
        errCode === 'invalid_api_key' ||
        errCode === 'missing_api_key' ||
        errCode === 'missing_ark_key' ||
        errCode === 'missing_speech_key' ||
        errCode === 'deepseek_401' ||
        m.content.includes('模型服务配置') ||
        m.content.includes('火山引擎配置') ||
        /未授权|鉴权失败|invalid_api_key|未配置.*(?:火山方舟|豆包语音|DeepSeek|API Key)|status_code\D*40[13]/i.test(m.content));
    const prevUserMsg = prevMessage?.role === 'user' ? prevMessage : null;
    const displayErrText = agentErrorText(m.content, errCode);
    const partial = hasRetainedWork(m);
    const missingTargets = prevUserMsg?.selectedNodeIds?.some((id) => !nodesById.has(id));
    const replayable = prevUserMsg && !partial && !missingTargets;
    if (m.supersededError) return (
      <details className="text-xs text-fg-muted">
        <summary className="cursor-pointer">本次尝试未完成，已重试</summary>{displayErrText}
      </details>
    );

    return (
      <div className={m.fromLiveStream ? undefined : 'lumen-anim-msg'}>
        <div className="flex flex-col gap-2.5 rounded-[12px] border border-danger/25 bg-danger/8 px-3.5 py-3">
          <div className="flex items-start gap-2.5">
            <AlertCircle className="mt-0.5 h-4 w-4 shrink-0 text-danger" strokeWidth={1.75} />
            <span className="min-w-0 flex-1 text-[13px] leading-relaxed text-fg">
              {displayErrText}
            </span>
          </div>
          {partial && <p className="pl-6 text-xs text-fg-muted">
            已有部分结果或画布改动，请在失败节点单独重试，或补充未完成的要求。
          </p>}
          {missingTargets && !partial && <p className="pl-6 text-xs text-fg-muted">原引用已变化，请重新选择对象后发送。</p>}
          {replayable && <p className="pl-6 text-xs text-fg-muted">
            原请求已保留。重试会重新提交{prevUserMsg.selectedNodeIds?.length ? '所选 ' + prevUserMsg.selectedNodeIds.length + ' 个对象' : '本条请求'}，可能产生新费用。
          </p>}
          {m.runId && <details className="pl-6 text-xs text-fg-muted">
            <summary className="cursor-pointer">诊断信息</summary>运行编号 {m.runId}
          </details>}
          {!readOnly && (needsKeyConfig || isBalanceErr || isBudgetErr || replayable) && (
            <div className="flex flex-wrap items-center gap-2 pl-6">
              {isBalanceErr && (
                <button
                  type="button"
                  onClick={() => onOpenSettings('providers')}
                  className="lm-press inline-flex h-7 items-center gap-1.5 rounded-full bg-cta px-3 text-[12px] font-medium text-cta-fg shadow-lm-cta transition hover:bg-cta-hover cursor-pointer"
                >
                  <Coins className="h-3.5 w-3.5" strokeWidth={1.75} />
                  <span>去充值 / 查看余额</span>
                </button>
              )}
              {isBudgetErr && (
                <button
                  type="button"
                  onClick={() => onOpenSettings('preferences')}
                  className="lm-press inline-flex h-7 items-center gap-1.5 rounded-full bg-cta px-3 text-[12px] font-medium text-cta-fg shadow-lm-cta transition hover:bg-cta-hover cursor-pointer"
                >
                  <Settings className="h-3.5 w-3.5" strokeWidth={1.75} />
                  <span>调整预算</span>
                </button>
              )}
              {needsKeyConfig && (
                <button
                  type="button"
                  onClick={() => onOpenSettings('providers')}
                  className="lm-press inline-flex h-7 items-center gap-1.5 rounded-full bg-cta px-3 text-[12px] font-medium text-cta-fg shadow-lm-cta transition hover:bg-cta-hover cursor-pointer"
                >
                  <Settings className="h-3.5 w-3.5" strokeWidth={1.75} />
                  <span>去设置</span>
                </button>
              )}
              {replayable && (
                <button
                  type="button"
                  onClick={() =>
                    onSendPrompt(prevUserMsg.content, prevUserMsg.selectedNodeIds ?? [], {
                      retryOf: m.runId || m.launchId,
                      retryOfRunId: m.runId,
                      focusedNodeIds: prevUserMsg.focusedNodeIds ?? [],
                      attachments: prevUserMsg.attachments,
                      pointAnchor: prevUserMsg.pointAnchor,
                      rawAnnotations: prevUserMsg.rawAnnotations,
                      characterIds: prevUserMsg.characterIds ?? [], turnBinding: prevUserMsg.turnBinding,
                      styleCardIds: prevUserMsg.styleCardIds,
                      styleTitles: prevUserMsg.styleTitles,
                      commentIds: prevUserMsg.commentIds,
                    })
                  }
                  className="inline-flex h-7 items-center gap-1 rounded-[8px] border border-danger/30 bg-control px-2.5 text-[12px] font-medium text-fg transition hover:border-danger/50 hover:bg-hover cursor-pointer"
                >
                  <RotateCcw className="h-3 w-3" strokeWidth={1.75} />
                  <span>重试</span>
                </button>
              )}
            </div>
          )}
        </div>
      </div>
    );
  }

  const displaySteps = m.steps ?? [];
  const involved = new Set(displaySteps.flatMap(step => step.nodeIds).filter(Boolean)).size;
  const stepCount = displaySteps.length;
  const hasReasoning = Boolean(m.reasoning && m.reasoning.trim());
  const outcomes = generationOutcomeParts(m.generationOutcomes);
  const changesetParts = buildChangesetSummaryParts(m.changesetSummary, outcomes.length > 0);
  const hasChangeset = Boolean(m.changesetSummary && m.changesetSummary.total > 0);
  const hasCost = typeof m.costCny === 'number' &&
    (m.costCny > 0 || m.hasUnpriced || m.costBasis === 'pending' || m.costBasis === 'unpriced');
  const isCostWarning = Boolean(
    hasCost &&
      typeof m.budgetCny === 'number' &&
      m.budgetCny > 0 &&
      m.costCny! / m.budgetCny >= 0.8,
  );
  const hasThinkingDuration = typeof m.thinkingSeconds === 'number';
  const hasFactualSummaryBar = m.reverted || stepCount > 0 || hasChangeset || hasCost || outcomes.length > 0;
  const canRevert = Boolean(m.reverted || (hasChangeset && m.runId));
  const isRevertingThis = isReverting;

  const factualSegments = [...outcomes];
  if (involved) factualSegments.push('涉及 ' + involved);
  if (involved && m.changesetSummary?.content === 0) factualSegments.push('内容更新 0');
  if (stepCount > 0) factualSegments.push(`执行 ${stepCount} 步`);
  factualSegments.push(...changesetParts);

  const primarySummaryText =
    factualSegments.length > 0
      ? factualSegments.join(' · ')
      : hasThinkingDuration
        ? `已思考 ${m.thinkingSeconds}s`
        : '';

  const costLabel = m.hasUnpriced || m.costBasis === 'unpriced' ? '部分计价'
    : m.costBasis === 'exact_usage' ? '用量核算'
    : m.costBasis === 'pending' ? '待核算' : '预估';
  const costTitle = m.hasUnpriced
    ? '部分未知模型费用未计入估算'
    : m.budgetCny
      ? `单次预算上限 ¥${formatCostCny(m.budgetCny)}`
      : `${costLabel}，以供应商账单为准`;

  const costAmount = hasCost && m.costCny! > 0 && m.costCny! < 0.01
    ? copy('少于 ¥0.01','少於 ¥0.01','Less than ¥0.01') : hasCost && !m.costCny && costLabel !== '用量核算' ? '' : '¥' + formatCostCny(m.costCny!);
  const showAgentHeader = !prevMessage || prevMessage.role !== 'assistant' || showTimeSep;

  const summaryLabelInner = (
    <>
      {m.generationOutcomes?.failed ? (
        <AlertCircle className="h-3.5 w-3.5 shrink-0 text-warn" strokeWidth={1.75} />
      ) : hasFactualSummaryBar ? (
        <CheckCircle2 className="h-3.5 w-3.5 shrink-0 text-ok" strokeWidth={1.75} />
      ) : (
        <Brain className="h-3.5 w-3.5 shrink-0 text-fg-muted" strokeWidth={1.75} />
      )}
      {primarySummaryText ? (
        <>
          <span className="truncate" title={primarySummaryText}>{primarySummaryText}</span>
          {hasCost && (
            <span
              title={costTitle}
              className={`shrink-0 font-mono text-[11px] tabular-nums ${
                isCostWarning
                  ? 'rounded-[6px] bg-warn/12 px-1.5 py-0.5 font-medium text-warn'
                  : 'text-fg-faint'
              }`}
            >
              · {costLabel} {costAmount}
              {m.hasUnpriced ? '*' : ''}
            </span>
          )}
        </>
      ) : hasCost ? (
        <span
          title={costTitle}
          className={`shrink-0 font-mono text-[11px] tabular-nums ${
            isCostWarning
              ? 'rounded-[6px] bg-warn/12 px-1.5 py-0.5 font-medium text-warn'
              : 'text-fg-faint'
          }`}
        >
          {costLabel} {costAmount}
          {m.hasUnpriced ? '*' : ''}
        </span>
      ) : null}
    </>
  );

  return (
    <div className={m.fromLiveStream ? 'space-y-2' : 'lumen-anim-msg space-y-2'}>
      {showTimeSep && hm && (
        <div className="pb-1 text-center text-[12px] text-fg-faint select-none tabular-nums">
          {hm}
        </div>
      )}

      {showAgentHeader && (
        <div className="flex items-center gap-2">
          <LumenLogo size={14} />
          <span className="text-[12px] font-medium text-fg-muted">Lumen Agent</span>
        </div>
      )}

      {(hasFactualSummaryBar || hasThinkingDuration) && (
        <div>
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex min-w-0 flex-wrap items-center gap-1.5">
              {canExpandProcess ? (
                <button
                  type="button"
                  onClick={() => onToggleSummary(m.id)}
                  className="inline-flex max-w-full items-center gap-1.5 rounded-[6px] py-0.5 text-left text-[12px] text-fg-muted transition-colors hover:text-fg cursor-pointer tabular-nums"
                >
                  {summaryLabelInner}
                  {summaryOpen ? (
                    <ChevronDown className="h-3.5 w-3.5 shrink-0 opacity-75" strokeWidth={1.75} />
                  ) : (
                    <ChevronRight className="h-3.5 w-3.5 shrink-0 opacity-75" strokeWidth={1.75} />
                  )}
                </button>
              ) : (
                <div className="inline-flex max-w-full items-center gap-1.5 py-0.5 text-left text-[12px] text-fg-muted tabular-nums">
                  {summaryLabelInner}
                </div>
              )}

              {!readOnly && isCostWarning && (
                <button
                  type="button"
                  onClick={() => onOpenSettings('preferences')}
                  className="rounded-[6px] px-1.5 py-0.5 text-[11px] font-medium text-warn hover:bg-warn/10 cursor-pointer"
                >
                  调整预算
                </button>
              )}
            </div>

            {canRevert &&
              (m.reverted ? (
                <RevertNotice summary={m.revertSummary} />
              ) : !readOnly ? (
                <button
                  type="button"
                  disabled={isRevertingThis || isRunBusy || isThisRunActive}
                  onClick={() => onRevertRun(m.runId!)}
                  title={
                    isRunBusy || isThisRunActive
                      ? '运行中无法撤销，请先停止'
                      : '撤销本次任务的所有更改（含画布、素材库、角色卡与模板）'
                  }
                  className="inline-flex shrink-0 items-center gap-1 rounded-[6px] border border-line bg-control px-2 py-0.5 text-[11px] font-medium text-fg-muted transition-colors hover:border-line-strong hover:bg-hover hover:text-fg disabled:cursor-not-allowed disabled:opacity-50 cursor-pointer"
                >
                  {isRevertingThis ? (
                    <Loader2 className="h-3 w-3 animate-spin" />
                  ) : (
                    <Undo2 className="h-3 w-3" strokeWidth={1.75} />
                  )}
                  <span>撤销</span>
                </button>
              ) : null)}
          </div>

          {canExpandProcess && summaryPresence.mounted && (
            <div
              inert={!summaryPresence.active || undefined}
              aria-hidden={!summaryPresence.active}
              className={`grid transition-[grid-template-rows,opacity,margin] duration-180 ease-out ${
                summaryPresence.active
                  ? 'mt-2 grid-rows-[1fr] opacity-100'
                  : 'mt-0 grid-rows-[0fr] opacity-0'
              }`}
            >
              <div className="overflow-hidden">
                <div className="space-y-2.5 rounded-[12px] border border-line bg-panel p-3 shadow-lm-sm">
                  {displaySteps.length > 0 && (
                    <div className="space-y-1.5">
                      {displaySteps.map((st, sIdx) => {
                        const uniqueStepNodeIds = Array.from(
                          new Set((st.nodeIds ?? []).filter(Boolean)),
                        );
                        const firstAvailable = uniqueStepNodeIds.find((id) => nodesById.has(id));
                        const firstStepNodeTitle =
                          firstAvailable
                            ? nodesById.get(firstAvailable)?.data.title?.trim() || ''
                            : '';
                        const isMcpStep =
                          st.tool === 'mcp_call' ||
                          st.summary.startsWith('等待确认外部写入') ||
                          st.summary.startsWith('调用外部连接器') ||
                          st.summary.startsWith('已确认调用外部连接器') ||
                          st.summary.startsWith('已取消外部连接器');
                        const isWaitingExternalWrite = st.summary.startsWith('等待确认外部写入');
                        return (
                          <div
                            key={`${m.id}_st_${st.step}_${sIdx}`}
                            className="flex flex-col gap-1 text-[12px]"
                          >
                            <div className="flex items-start justify-between gap-2">
                              <div className="flex min-w-0 items-start gap-2">
                                {st.status === 'error' ? (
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
                                <span className="min-w-0 leading-relaxed text-fg-muted">
                                  {historicalStepSummary(st.summary)}
                                </span>
                              </div>
                              {firstAvailable && (
                                <button
                                  type="button"
                                  title={
                                    firstStepNodeTitle
                                      ? `查看：${firstStepNodeTitle}`
                                      : '在画布中定位节点'
                                  }
                                  onClick={() => onFocusNode(firstAvailable)}
                                  className="shrink-0 rounded-[6px] border border-line bg-control px-1.5 py-0.5 text-[11px] font-medium text-fg-muted transition-colors hover:border-line-strong hover:text-fg cursor-pointer"
                                >
                                  查看
                                </button>
                              )}
                            </div>
                            {uniqueStepNodeIds.length > 0 && (
                              <div className="flex flex-wrap items-center gap-1 pl-5.5">
                                {uniqueStepNodeIds.slice(0, 6).map((nid) => {
                                  const nd = nodesById.get(nid);
                                  if (!nd) return (
                                    <span className="text-fg-faint" key={nid}>
                                      {st.nodeTitles?.[nid] && <>{st.nodeTitles[nid]} · </>}
                                      {m.reverted ? '撤销后不可用' : '节点已移除'}
                                    </span>
                                  );
                                  const chipTitle = nd.data.title?.trim() || '定位节点';
                                  const StepIcon =
                                    nd?.type === 'mediaNode'
                                      ? getModalityIcon(nd.data.modality)
                                      : nd?.type === 'groupNode'
                                        ? Layers
                                        : undefined;
                                  return (
                                    <button
                                      key={`${m.id}_st_${st.step}_${nid}`}
                                      type="button"
                                      title={`定位到：${chipTitle}`}
                                      onClick={() => onFocusNode(nid)}
                                      className="inline-flex max-w-[144px] items-center gap-1 rounded-[6px] border border-line bg-control px-1.5 py-0.5 text-[11px] font-medium text-fg-muted transition-colors hover:border-line-strong hover:text-fg cursor-pointer"
                                    >
                                      {StepIcon && (
                                        <StepIcon
                                          className="h-3 w-3 shrink-0 opacity-75"
                                          strokeWidth={1.75}
                                        />
                                      )}
                                      <span className="truncate">{chipTitle}</span>
                                    </button>
                                  );
                                })}
                                {uniqueStepNodeIds.length > 6 && (
                                  <span className="px-1 text-[11px] text-fg-faint tabular-nums">
                                    +{uniqueStepNodeIds.length - 6}
                                  </span>
                                )}
                              </div>
                            )}
                          </div>
                        );
                      })}
                    </div>
                  )}

                  {hasReasoning && (
                    <div className="max-h-52 overflow-y-auto border-l-2 border-line-strong pl-3 text-[12px] leading-relaxed whitespace-pre-wrap text-fg-muted">
                      {m.reasoning}
                    </div>
                  )}

                  {hasCost && m.costBreakdown && (
                    <div
                      className={`flex flex-wrap items-center gap-2 font-mono text-[11px] text-fg-faint tabular-nums ${
                        stepCount > 0 || hasReasoning ? 'border-t border-line pt-2' : ''
                      }`}
                    >
                      <RunSpend message={m} />
                      <span>模型 ¥{formatCostCny(m.costBreakdown.llm)}</span>
                      <span>·</span>
                      <span>生成 ¥{formatCostCny(m.costBreakdown.generation)}</span>
                      <span>·</span>
                      <span>工具 ¥{formatCostCny(m.costBreakdown.tools)}</span>
                      {m.hasUnpriced && (
                        <span className="font-sans text-warn">（部分费用未计入）</span>
                      )}
                    </div>
                  )}
                </div>
              </div>
            </div>
          )}
        </div>
      )}

      {m.content && (
        <AssistantReplyBody
          text={m.content}
          nodesByTitle={nodesByTitle}
          nodesById={nodesById}
          onFocusNode={onFocusNode}
          {...(m.entityLinks ? { entityLinks: m.entityLinks } : {})}
        />
      )}

      {m.searchSources && m.searchSources.length > 0 && (
        <div className="flex flex-wrap items-center gap-1.5 pt-0.5">
          <span className="inline-flex items-center gap-1 text-[11px] text-fg-faint tabular-nums">
            <Globe className="h-3 w-3" strokeWidth={1.75} />
            <span>已参考 {m.searchSources.length} 个网页：</span>
          </span>
          {m.searchSources.map((src, sIdx) => {
            const safeUrl =
              typeof src.url === 'string' && /^https?:\/\//i.test(src.url.trim())
                ? src.url.trim()
                : null;
            const label = src.title || src.site || '来源';
            return safeUrl ? (
              <a
                key={`${safeUrl}_${sIdx}`}
                href={safeUrl}
                target="_blank"
                rel="noreferrer"
                title={src.snippet || src.title}
                className="inline-flex max-w-[190px] items-center gap-1 rounded-[6px] border border-line bg-control px-2 py-0.5 text-[11px] text-fg-muted transition-colors hover:border-line-strong hover:text-fg"
              >
                <span className="truncate">{label}</span>
                <ExternalLink className="h-2.5 w-2.5 shrink-0 opacity-65" strokeWidth={1.75} />
              </a>
            ) : (
              <span
                key={`${src.url || label}_${sIdx}`}
                title={src.snippet || src.title}
                className="inline-flex max-w-[190px] items-center gap-1 rounded-[6px] border border-line bg-control px-2 py-0.5 text-[11px] text-fg-muted"
              >
                <span className="truncate">{label}</span>
              </span>
            );
          })}
        </div>
      )}

      {m.clientActions &&
        m.clientActions.length > 0 &&
        (() => {
          const isRichAction = (act: string) =>
            act === 'ask_specs' ||
            act === 'present_deliverables' ||
            act === 'compare_candidates';
          const richActions = m.clientActions.filter((a) => isRichAction(a.action));
          const hasSimpleActions = m.clientActions.some((a) => !isRichAction(a.action));
          return (
            <>
              {richActions.map((act, rIdx) =>
                act.action === 'ask_specs' ? (
                  <CreativeSpecsCard
                    key={`${m.id}_specs_${act.label ?? ''}_${rIdx}`}
                    action={act}
                    isLastMessage={isLastMessage}
                    isRunBusy={isRunBusy}
                    readOnly={readOnly}
                    nextMessageContent={
                      nextMessage?.role === 'user' ? nextMessage.content : null
                    }
                    onSendPrompt={onSendPrompt}
                  />
                ) : act.action === 'compare_candidates' ? (
                  <CandidateComparisonCard
                    nextChoice={nextMessage?.role === 'user' ? nextMessage.turnBinding?.candidate : undefined}
                    key={`${m.id}_cmp_${act.label ?? ''}_${rIdx}`}
                    action={act}
                    nodesById={nodesById}
                    isRunBusy={isRunBusy}
                    readOnly={readOnly}
                    nextMessageContent={
                      nextMessage?.role === 'user' ? nextMessage.content : null
                    }
                    onFocusNode={onFocusNode}
                    onPreviewNode={onPreviewNode}
                    onSendPrompt={onSendPrompt}
                  />
                ) : (
                  <DeliverablesShowcaseCard
                    key={`${m.id}_deliv_${act.label ?? ''}_${rIdx}`}
                    action={act}
                    nodesById={nodesById}
                    onFocusNode={onFocusNode}
                    onPreviewNode={onPreviewNode}
                  />
                ),
              )}
              {hasSimpleActions && (
                <ClientActionButtons
                  actions={m.clientActions ?? []}
                  keyPrefix={m.id}
                  downloadingActionKey={downloadingActionKey}
                  onClientAction={onClientAction}
                  readOnly={readOnly}
                />
              )}
            </>
          );
        })()}

      {!readOnly &&
        !m.isError &&
        (m.errorCode === 'step_limit_reached' || m.errorCode === 'loop_breaker') && (
          <div className="pt-1">
            <button
              type="button"
              disabled={isRunBusy}
              onClick={() => onSendPrompt('继续推进剩余步骤')}
              className="inline-flex h-8 items-center gap-1.5 rounded-[8px] border border-warn/30 bg-warn/10 px-3 text-[12px] font-medium text-warn transition-colors hover:border-warn/50 hover:bg-warn/15 disabled:opacity-45 cursor-pointer disabled:cursor-not-allowed"
            >
              <span>继续推进剩余步骤</span>
              <ArrowRight className="h-3.5 w-3.5" strokeWidth={1.75} />
            </button>
          </div>
        )}

      {!readOnly &&
        isLastMessage &&
        !showLiveStreamCard &&
        !m.clientActions?.some(
          (a) => a.action === 'ask_specs' || a.action === 'compare_candidates',
        ) &&
        m.suggestions &&
        m.suggestions.length > 0 && (
          <div className="flex flex-wrap gap-1.5 pt-1">
            {m.suggestions.map((opt, oIdx) => (
              <button
                key={`${m.id}_sug_${oIdx}`}
                type="button"
                onClick={() => onSendPrompt(opt)}
                className="rounded-[6px] border border-line bg-control px-2.5 py-1 text-[12px] font-medium text-fg-muted transition-colors hover:border-line-strong hover:text-fg cursor-pointer"
              >
                {opt}
              </button>
            ))}
          </div>
        )}

      {reactions.length > 0 && (
        <div className="flex flex-wrap gap-1.5 pt-0.5">
          {reactions.map((em) => (
            <button
              key={em}
              type="button"
              onClick={() => onToggleReaction(m.id, em)}
              className="inline-flex items-center gap-1 rounded-[6px] border border-line bg-control px-2 py-0.5 text-[12px] tabular-nums cursor-pointer hover:border-line-strong"
            >
              <span>{em}</span>
              <span className="text-[11px] text-fg-muted">1</span>
            </button>
          ))}
        </div>
      )}

      <div className="flex items-center gap-1 pt-0.5 text-fg-faint">
        <div data-msg-react="true" className="relative">
          <button
            type="button"
            onClick={() => onToggleReactionPicker(m.id)}
            title="添加回应"
            className="flex h-7 w-7 items-center justify-center rounded-[8px] transition-colors hover:bg-control hover:text-fg cursor-pointer"
          >
            <SmilePlus className="h-3.5 w-3.5" strokeWidth={1.75} />
          </button>

          {reactionPickerOpen && (
            <div
              style={{ zIndex: LAYERS.INLINE_POPOVER }}
              className="lumen-anim-popover-up-left absolute bottom-full left-0 mb-1.5 flex items-center gap-1 rounded-[8px] border border-line-strong bg-elevated px-1.5 py-1 shadow-lm-md"
            >
              {QUICK_REACTIONS.map((em) => (
                <button
                  key={em}
                  type="button"
                  onClick={() => onToggleReaction(m.id, em)}
                  className="flex h-7 w-7 items-center justify-center rounded-[6px] text-[14px] transition-colors hover:bg-control cursor-pointer"
                >
                  {em}
                </button>
              ))}
            </div>
          )}
        </div>

        <button
          type="button"
          onClick={() => onCopyText(m.id, m.content)}
          title="复制内容"
          className="flex h-7 w-7 items-center justify-center rounded-[8px] transition-colors hover:bg-control hover:text-fg cursor-pointer"
        >
          {copiedId === m.id ? (
            <Check className="h-3.5 w-3.5 text-ok" strokeWidth={2} />
          ) : (
            <Copy className="h-3.5 w-3.5" strokeWidth={1.75} />
          )}
        </button>

        {!readOnly && (
          <div data-msg-more="true" className="relative">
            <button
              type="button"
              onClick={() => onToggleMoreMenu(m.id)}
              title="更多操作"
              className="flex h-7 w-7 items-center justify-center rounded-[8px] transition-colors hover:bg-control hover:text-fg cursor-pointer"
            >
              <MoreHorizontal className="h-4 w-4" strokeWidth={1.75} />
            </button>

            {moreMenuOpen && (
              <div
                style={{ zIndex: LAYERS.INLINE_POPOVER }}
                className="lumen-anim-popover-up-left absolute bottom-full left-0 mb-1.5 w-44 rounded-[8px] border border-line-strong bg-elevated p-1 text-[12px] text-fg shadow-lm-md"
              >
                <button
                  type="button"
                  onClick={() => {
                    onCloseMoreMenu();
                    onSaveAsTextNode(m.content);
                  }}
                  className="flex w-full items-center gap-2 rounded-[6px] px-2.5 py-1.5 text-left transition-colors hover:bg-control cursor-pointer"
                >
                  <FileText className="h-3.5 w-3.5 text-fg-muted" strokeWidth={1.75} />
                  <span>存为画布文本节点</span>
                </button>
                {prevMessage?.role === 'user' && (
                  <button
                    type="button"
                    onClick={() => {
                      onCloseMoreMenu();
                      onSendPrompt(prevMessage.content, prevMessage.selectedNodeIds ?? [], {
                        focusedNodeIds: prevMessage.focusedNodeIds ?? [],
                        attachments: prevMessage.attachments,
                        pointAnchor: prevMessage.pointAnchor,
                        rawAnnotations: prevMessage.rawAnnotations,
                        characterIds: prevMessage.characterIds ?? [], turnBinding: prevMessage.turnBinding,
                        styleCardIds: prevMessage.styleCardIds,
                        styleTitles: prevMessage.styleTitles,
                        commentIds: prevMessage.commentIds,
                      });
                    }}
                    className="flex w-full items-center gap-2 rounded-[6px] px-2.5 py-1.5 text-left transition-colors hover:bg-control cursor-pointer"
                  >
                    <RotateCcw className="h-3.5 w-3.5 text-fg-muted" strokeWidth={1.75} />
                    <span>重新生成回复</span>
                  </button>
                )}
              </div>
            )}
          </div>
        )}

        <RelativeMessageTime
          iso={m.createdAt}
          className="ml-1 text-[11.5px] text-fg-faint tabular-nums select-none"
        />
      </div>
    </div>
  );
});
