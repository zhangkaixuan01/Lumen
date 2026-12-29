import { agentSetupHint } from '@/lib/agentSetup';
import { useAgentOptions } from '@/hooks/useAgentOptions';
import { shortcut } from '@/lib/canvasShortcuts';
import { isStopCommand, withTimelineTarget } from '@/lib/timelineTarget';
import { captureApprovalGuard } from '@/components/chat/useApprovalSelection';
import { recordStopReceipt } from '@/store/stopReceipt';
import { agentErrorText, hasRetainedWork } from '@/lib/agentFeedback';
import { getSessionGeneration } from '@/store/useNavigationStore';
import { promptForFailure } from '@/store/runtimeSubmissions';
import type { SubmittedPrompt } from '@/store/runtimeState';
import {
  lazy,
  Suspense,
  memo,
  type MutableRefObject,
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from 'react';
import {
  AlertCircle,
  ArrowUp,
  Brain,
  Check,
  CheckCircle2,
  ChevronDown,
  Compass,
  Gem,
  Globe,
  Layers,
  Loader2,
  Lock,
  MapPin,
  Mic,
  Palette,
  PanelRightOpen,
  Paperclip,
  PenTool,
  Plus,
  RotateCcw,
  Sparkles,
  Square,
  Timer,
  TimerOff,
  X,
  Zap,
} from 'lucide-react';
import {
  approveRunGenerationsApi,
  confirmAgentActionApi,
  downloadBatchZipApi,
  fetchCanvasRuntimeSnapshot,
  rejectRunGenerationsApi,
  revertReceptionRunApi,
  stopReceptionRunApi,
  triggerCanvasReceptionRun as triggerReceptionRun,
  updateUserPreferencesApi,
  uploadAssetApi,
} from '@/api';
import { buildUploadedNodeOutput } from '@/api/library';
import {
  FloatingDeleteConfirmationCards,
  FloatingWaitingApprovalCard,
  formatConfirmResolvedToast,
  isStaleConfirmationError,
  type SelectiveApproveOptions,
} from '@/components/chat/ApprovalCards';
import {
  getMemoryScopeBannerLabel,
  undoSavedMemory,
} from '@/components/chat/CanvasMemoryPopover';
import { getModalityIcon } from '@/components/chat/chatHelpers';
import { McpPlusMenuSection } from '@/components/common/McpPlusMenuSection';
import {
  FloatingAgentReplyCard,
  FloatingRunProgressPill,
} from '@/components/chat/TaskProgressPanel';
import { usePromptHistory } from '@/components/chat/usePromptHistory';
import { useVoiceAsr } from '@/components/chat/useVoiceAsr';
import {
  type AtMentionCandidate,
  AtMentionMenu,
  type AtMentionMatch,
  buildAtMentionCandidates,
  buildMentionRightGuard,
  mentionStart,
  countMentionOccurrences,
  detectAtMentionAtCursor,
  spliceAtMention,
  stripSingleMentionTokenFromText,
} from '@/components/common/AtMentionMenu';
import { GenerationModeChip } from '@/components/common/GenerationModeChip';
import { MediaThumbPreview } from '@/components/common/MediaThumbPreview';
import { useRequestEditModalStore } from '@/components/common/RequestEditPermissionModal';
import {
  applySlashDirectorCommand,
  detectSlashCommandQuery,
  filterSlashCommands,
  SlashCommandMenu,
  type SlashCommandItem,
} from '@/components/common/SlashCommandMenu';
import {
  detectHashStyleAtCursor,
  type HashStyleMatch,
  spliceHashStyleQuery,
  StyleMentionMenu,
  type StyleMentionMenuHandle,
} from '@/components/common/StyleMentionMenu';
import { warmStyleMentionCache } from '@/store/styleMentionCache';
import { Badge, Button, IconButton, Kbd, Tooltip } from '@/components/ui';
import {
  isAgentProviderConfigured,
  isVolcengineAgentModel,
  type MediaQualityTier,
} from '@/config/models';
import { useEscapeLayer } from '@/hooks/useEscapeLayer';
import { resolveActiveCanvasUploadSpace } from '@/lib/canvasUpload';
import { downloadReceipts } from '@/lib/delivery';
import { markGeneration } from '@/lib/generationTiming';
import { composerFactsKey } from '@/lib/mediaFacts';
import { resolveEffectiveGenerationMode } from '@/lib/generationModeSync';
import { LAYERS } from '@/lib/layers';
import { validateMediaUploadFile } from '@/lib/mediaTools';
import { resolveViewportFlowRect } from '@/lib/viewportGeometry';
import { useAuthStore } from '@/store/useAuthStore';
import {
  flushPendingNodeMutations,
  mergeActiveCharacterCards,
  useCanvasStore,
} from '@/store/useCanvasStore';
import { useChatStreamStore } from '@/store/useChatStreamStore';
import { usePreferencesStore } from '@/store/usePreferencesStore';
import {
  buildFallbackStyleRefs,
  isRunTerminated,
  markRunTerminated,
  parseChangesetSummary,
  placeAgentCursorForSend,
  resolveThreadIdForRun,
  useRuntimeStore,
} from '@/store/useRuntimeStore';
import type {
  AgentClientAction,
  CharacterCardItem,
  LumenNode,
  MessageAttachmentItem,
  NodeModality,
  SelectedStyleRef,
  StyleCardItem,
} from '@/types/canvas';

const ComposerScope = lazy(async () => ({
  default: (await import('@/components/chat/ComposerScope')).ComposerScope,
}));

function escapeRegExp(raw: string): string {
  return raw.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
}

function extractReferencedCharacterIds(
  messageText: string,
  activeCards: CharacterCardItem[],
  trackedIds: Map<string, string>,
): string[] {
  if (!messageText || activeCards.length === 0) return [];
  const cardById = new Map<string, CharacterCardItem>();
  const tokenEntries: { token: string; cardId: string; isPrimary: boolean }[] = [];
  for (const c of activeCards) {
    const cleanName = (c?.name || '').trim().replace(/^@+/, '');
    if (!cleanName || !c.id) continue;
    cardById.set(c.id, c);
    tokenEntries.push({ token: cleanName, cardId: c.id, isPrimary: true });
    for (const rawAlias of c.aliases ?? []) {
      const alias = (rawAlias || '').trim().replace(/^@+/, '');
      if (alias && alias.toLowerCase() !== cleanName.toLowerCase()) {
        tokenEntries.push({ token: alias, cardId: c.id, isPrimary: false });
      }
    }
  }
  if (tokenEntries.length === 0) return [];

  tokenEntries.sort((a, b) => {
    if (b.token.length !== a.token.length) return b.token.length - a.token.length;
    const aTracked = Number(trackedIds.has(a.cardId));
    const bTracked = Number(trackedIds.has(b.cardId));
    if (bTracked !== aTracked) return bTracked - aTracked;
    return Number(b.isPrimary) - Number(a.isPrimary);
  });

  const tokenToCardId = new Map<string, string>();
  for (const entry of tokenEntries) {
    const lower = entry.token.toLowerCase();
    if (!tokenToCardId.has(lower)) {
      tokenToCardId.set(lower, entry.cardId);
    }
  }

  const claimed = new Array<boolean>(messageText.length).fill(false);
  const isClaimed = (start: number, end: number): boolean => {
    for (let i = start; i < end; i += 1) {
      if (claimed[i]) return true;
    }
    return false;
  };
  const claim = (start: number, end: number): void => {
    for (let i = start; i < end; i += 1) {
      claimed[i] = true;
    }
  };

  const matchedIds = new Set<string>();
  const orderedTokens = Array.from(tokenToCardId.keys());
  const altPattern = orderedTokens
    .map((tok) => `${escapeRegExp(tok)}${buildMentionRightGuard(tok)}`)
    .join('|');
  if (altPattern) {
    const atRe = new RegExp(`${mentionStart}(${altPattern})`, 'gi');
    let m: RegExpExecArray | null;
    while ((m = atRe.exec(messageText)) !== null) {
      const start = m.index;
      const end = start + m[0].length;
      if (isClaimed(start, end)) continue;
      const hitToken = (m[1] || '').toLowerCase();
      const cid = tokenToCardId.get(hitToken);
      if (cid) {
        claim(start, end);
        matchedIds.add(cid);
      }
    }
  }

  const delimAltPattern = orderedTokens.map((tok) => escapeRegExp(tok)).join('|');
  if (delimAltPattern) {
    for (const pat of [
      `\\[(${delimAltPattern})\\]`,
      `「(${delimAltPattern})」`,
      `【(${delimAltPattern})】`,
    ]) {
      const delimRe = new RegExp(pat, 'gi');
      let m: RegExpExecArray | null;
      while ((m = delimRe.exec(messageText)) !== null) {
        const start = m.index;
        const end = start + m[0].length;
        if (isClaimed(start, end)) continue;
        const hitToken = (m[1] || '').toLowerCase();
        const cid = tokenToCardId.get(hitToken);
        if (cid) {
          claim(start, end);
          matchedIds.add(cid);
        }
      }
    }
  }

  // Fallback for trackedIds ONLY against unclaimed spans after longest-first span-claiming
  for (const [cid, trackedName] of trackedIds.entries()) {
    if (matchedIds.has(cid)) continue;
    const card = cardById.get(cid);
    if (!card) continue;
    const namesToCheck = Array.from(
      new Set(
        [
          (card.name || '').trim().replace(/^@+/, ''),
          (trackedName || '').trim().replace(/^@+/, ''),
          ...(card.aliases ?? []).map((a) => (a || '').trim().replace(/^@+/, '')),
        ].filter(Boolean),
      ),
    );
    let hitUnclaimed = false;
    for (const tok of namesToCheck) {
      const re = new RegExp(`${mentionStart}${escapeRegExp(tok)}${buildMentionRightGuard(tok)}`, 'gi');
      let m: RegExpExecArray | null;
      while ((m = re.exec(messageText)) !== null) {
        const start = m.index;
        const end = start + m[0].length;
        if (!isClaimed(start, end)) {
          claim(start, end);
          hitUnclaimed = true;
          break;
        }
      }
      if (hitUnclaimed) break;
    }
    if (hitUnclaimed) {
      matchedIds.add(card.id);
    }
  }

  return Array.from(matchedIds);
}

interface BottomTaskComposerProps {
  onFocusNode: (nodeId: string) => void;
  getViewportCenter: () => { x: number; y: number };
}

interface ComposerRefItem {
  id: string;
  title: string;
  modality: NodeModality;
  isGroup?: boolean;
  thumb: string;
  poster?: string;
  textPreview: string;
}

function RefThumbCard({
  item,
  sizeClass,
  onRemove,
}: {
  item: ComposerRefItem;
  sizeClass: string;
  onRemove: (id: string) => void;
}) {
  const RIcon = item.isGroup ? Layers : getModalityIcon(item.modality);
  const hasVisualThumb =
    !item.isGroup &&
    (item.modality === 'image' || item.modality === 'video') &&
    Boolean(item.thumb);

  return (
    <div
      className="group/cref relative shrink-0"
      onClick={(e) => e.stopPropagation()}
    >
      <div
        className={`flex items-center justify-center overflow-hidden rounded-[8px] border border-line bg-control ${sizeClass}`}
      >
        {hasVisualThumb ? (
          <MediaThumbPreview
            url={item.thumb}
            poster={item.poster}
            modality={item.modality}
            alt={item.title}
            className="h-full w-full object-cover select-none"
          />
        ) : (
          <RIcon className="h-3.5 w-3.5 text-fg-muted" />
        )}
      </div>

      <button
        type="button"
        title="移除该参考"
        onClick={(e) => {
          e.stopPropagation();
          onRemove(item.id);
        }}
        className="absolute -top-1.5 -right-1.5 z-20 flex h-4 w-4 items-center justify-center rounded-[5px] border border-line-strong bg-elevated text-fg-muted opacity-0 shadow-lm-sm transition-opacity duration-120 group-hover/cref:opacity-100 hover:bg-danger hover:text-white cursor-pointer"
      >
        <X className="h-2.5 w-2.5" />
      </button>

      {/* Hover Preview Popover */}
      <div
        style={{ zIndex: LAYERS.INLINE_POPOVER }}
        className="pointer-events-none absolute bottom-full left-1/2 mb-2.5 -translate-x-1/2 translate-y-1 opacity-0 transition-[opacity,transform] duration-150 ease-[var(--ease-out-smooth)] group-hover/cref:translate-y-0 group-hover/cref:opacity-100"
      >
        {hasVisualThumb ? (
          <div className="relative w-[196px] overflow-hidden rounded-[10px] border border-line-strong bg-elevated shadow-lm-lg">
            <MediaThumbPreview
              url={item.thumb}
              poster={item.poster}
              modality={item.modality}
              alt={item.title}
              className="max-h-[136px] w-full object-cover"
            />
            <div className="pointer-events-none absolute inset-x-0 bottom-0 bg-gradient-to-t from-black/80 via-black/40 to-transparent px-2.5 pt-5 pb-1.5 text-center">
              <span className="block truncate text-[12px] font-medium text-white">
                @{item.title}
              </span>
            </div>
          </div>
        ) : (
          <div className="w-[196px] rounded-[10px] border border-line-strong bg-elevated p-2.5 shadow-lm-lg">
            <div className="mb-1 flex items-center gap-1.5 text-[12px] font-medium text-fg">
              <RIcon className="h-3.5 w-3.5 shrink-0 text-fg-muted" />
              <span className="truncate">@{item.title}</span>
            </div>
            <p className="line-clamp-4 text-[11px] leading-relaxed text-fg-muted">
              {item.textPreview.trim() || (item.isGroup ? '画布编组' : '画布参考节点')}
            </p>
          </div>
        )}
      </div>
    </div>
  );
}

/**
 * Isolated Viewport Suggestion Pill rendered inside the lightweight `BottomTaskComposer` outer shell.
 * Subscribes only to `viewportSuggestion` and `canvasToolMode`.
 */
const ViewportSuggestionPill = memo(function ViewportSuggestionPill() {
  const viewportSuggestion = useRuntimeStore((s) => s.viewportSuggestion);
  const canvasToolMode = useRuntimeStore((s) => s.canvasToolMode);
  const setViewportSuggestion = useRuntimeStore((s) => s.setViewportSuggestion);
  const pulseFlashingNodes = useRuntimeStore((s) => s.pulseFlashingNodes);
  const requestViewportFocus = useRuntimeStore((s) => s.requestViewportFocus);

  if (!viewportSuggestion || canvasToolMode === 'annotate') return null;

  return (
    <div className="lumen-anim-pill-float pointer-events-auto flex max-w-[min(580px,calc(var(--lumen-stage-w,100vw)-88px))] shrink-0 items-center gap-2.5 rounded-[10px] border border-line-strong bg-elevated/95 py-1.5 pr-2 pl-3 text-[12px] text-fg shadow-lm-md backdrop-blur-md">
      <Compass className="h-3.5 w-3.5 shrink-0 text-accent" />
      <span className="max-w-[240px] truncate font-medium">
        {viewportSuggestion.label || `Agent 更新了 ${viewportSuggestion.nodeIds.length} 个对象`}
      </span>
      <Button
        size="sm"
        variant="primary"
        onClick={() => {
          const ids = viewportSuggestion.nodeIds;
          const doHighlight = viewportSuggestion.highlight !== false;
          setViewportSuggestion(null);
          if (doHighlight) pulseFlashingNodes(ids);
          requestViewportFocus({ nodeIds: ids, highlight: doHighlight, ts: Date.now() });
        }}
        className="!h-6 !px-2.5 !text-[11px]"
      >
        跳转查看
      </Button>
      <IconButton
        size="xs"
        title="忽略"
        aria-label="忽略跳转提示"
        onClick={() => setViewportSuggestion(null)}
      >
        <X className="h-3.5 w-3.5" />
      </IconButton>
    </div>
  );
});

/**
 * Standalone Error / Completion / Delivered Banner that remains active even when `receptionOpen === true`.
 */
const StandaloneComposerBanner = memo(function StandaloneComposerBanner({
  receptionOpen,
  onFocusNode,
  onRetryPrompt,
}: {
  receptionOpen: boolean;
  onFocusNode: (nodeId: string) => void;
  onRetryPrompt: (info: SubmittedPrompt) => void;
}) {
  const canEditActiveCanvas = useCanvasStore((s) => s.canEditActiveCanvas);
  const composerBanner = useRuntimeStore((s) => s.composerBanner);
  const setComposerBanner = useRuntimeStore((s) => s.setComposerBanner);
  const hasFloatingAgentCard = useRuntimeStore((s) => Boolean(s.floatingAgentCard));
  const canvasId = useCanvasStore((s) => s.activeCanvasId);
  const threads = useCanvasStore((s) => s.threads);
  const activeThreadId = useCanvasStore((s) => s.activeThreadId);
  const retryInfo = useRuntimeStore((s) => promptForFailure(s.submittedPrompts, s.composerBanner, canvasId));
  const openSettingsModal = useRuntimeStore((s) => s.openSettingsModal);

  const partial = useRuntimeStore((s) => Boolean(retryInfo?.runId &&
    s.messagesByThread[retryInfo.threadId]?.some((m) => m.runId === retryInfo.runId && hasRetainedWork(m))));
  const missingTargets = useCanvasStore((s) => retryInfo?.selectedNodeIds?.some((id) =>
    !s.nodes.some((n) => n.id === id)));
  const retryThread = retryInfo && threads.find((t) => t.id === retryInfo.threadId);
  const retryIsCurrent = retryThread && retryThread.id === (
    activeThreadId || threads.find((t) => t.role === 'reception_desk')?.id || threads[0]?.id
  );

  const errorBannerMeta = useMemo(() => {
    if (composerBanner?.kind !== 'error') return null;
    const code = (composerBanner.errorCode ?? '').toLowerCase();
    const msg = composerBanner.text || '';
    const isBudget = code === 'budget_exceeded' || msg.includes('预算');
    const isKey =
      !isBudget &&
      (code === 'missing_api_key' ||
        code === 'invalid_api_key' ||
        code === '401' ||
        code === 'deepseek_401' ||
        code === 'ark_401' ||
        code === 'volcengine_401' ||
        code === 'missing_ark_key' ||
        code === 'missing_speech_key' ||
        msg.includes('模型服务配置') ||
        /未授权|鉴权失败|invalid_api_key|未配置.*(?:火山|DeepSeek|API Key)|status_code\D*40[13]/i.test(msg));
    return { isBudget, isKey };
  }, [composerBanner]);

  const showStandaloneBanner = Boolean(
    composerBanner &&
      (composerBanner.kind === 'error' ||
        (composerBanner.kind === 'completed' && (receptionOpen || !hasFloatingAgentCard)) ||
        (receptionOpen &&
          (composerBanner.kind === 'delivered' || composerBanner.kind === 'waiting_generation'))),
  );

  if (!showStandaloneBanner || !composerBanner) return null;

  return (
    <div className="lumen-anim-pill-float pointer-events-auto flex max-w-[min(600px,calc(var(--lumen-stage-w,100vw)-88px))] shrink-0 flex-wrap items-center gap-2.5 rounded-[10px] border border-line-strong bg-elevated/95 px-3 py-1.5 text-[12px] text-fg shadow-lm-md backdrop-blur-md">
      {composerBanner.kind === 'delivered' && (
        <>
          <Sparkles className="h-3.5 w-3.5 shrink-0 text-accent" />
          <span className="truncate">{composerBanner.agentText}</span>
        </>
      )}

      {composerBanner.kind === 'waiting_generation' && (
        <>
          <Sparkles className="h-3.5 w-3.5 shrink-0 animate-pulse text-accent" />
          <span className="truncate font-medium">
            等待生成完成后继续审片
            {composerBanner.titles.length > 0
              ? `（${composerBanner.titles.length} 项进行中）`
              : ''}
          </span>
        </>
      )}

      {composerBanner.kind === 'completed' && (
        <>
          <CheckCircle2 className="h-3.5 w-3.5 shrink-0 text-ok" />
          <button
            type="button"
            onClick={() => {
              if (composerBanner.nodeId) onFocusNode(composerBanner.nodeId);
            }}
            className="font-medium text-ok hover:underline cursor-pointer"
          >
            已完成 {composerBanner.count} 项 · 点击定位 →
          </button>
        </>
      )}

      {composerBanner.kind === 'error' && (
        <>
          <AlertCircle className="h-3.5 w-3.5 shrink-0 text-danger" />
          <span className="max-w-[300px] truncate text-danger">
            {agentErrorText(composerBanner.text, composerBanner.errorCode)}
          </span>
          {canEditActiveCanvas && errorBannerMeta?.isKey && (
            <Button
              size="sm"
              variant="primary"
              onClick={() => openSettingsModal(true, 'providers')}
              className="!h-6 !px-2.5 !text-[11px]"
            >
              去配置 API Key
            </Button>
          )}
          {canEditActiveCanvas && errorBannerMeta?.isBudget && (
            <Button
              size="sm"
              variant="secondary"
              onClick={() => openSettingsModal(true, 'preferences')}
              className="!h-6 !px-2.5 !text-[11px]"
            >
              调整预算
            </Button>
          )}
          {canEditActiveCanvas && composerBanner.retry && !retryThread && (
            <span className="text-fg-muted">无法恢复原请求，请在原会话核对后重新发送</span>
          )}
          {canEditActiveCanvas && retryIsCurrent && (partial || missingTargets) && (
            <span className="text-fg-muted">{partial ? '已有部分结果，请单独重试失败节点' : '原引用已变化，请重新选择对象'}</span>
          )}
          {canEditActiveCanvas && retryThread && retryInfo && retryIsCurrent && !partial && !missingTargets && (
            <span className="text-fg-muted">
              {retryInfo.selectedNodeIds?.length ? '原选 ' + retryInfo.selectedNodeIds.length + ' 个对象，' : ''}
              重发可能产生新费用
            </span>
          )}
          {canEditActiveCanvas && retryThread && retryInfo && (!retryIsCurrent || (!partial && !missingTargets)) && (
            <button
              type="button"
              onClick={() => {
                if (retryIsCurrent) onRetryPrompt(retryInfo);
                else useCanvasStore.getState().setActiveThreadId(retryThread.id);
              }}
              className="inline-flex shrink-0 items-center gap-1 font-medium text-fg hover:text-accent cursor-pointer"
            >
              <RotateCcw className="h-3 w-3" />
              <span>{retryIsCurrent ? '重发' : '回原会话'}</span>
            </button>
          )}
        </>
      )}

      <IconButton
        size="xs"
        aria-label="关闭提示横幅"
        onClick={() => setComposerBanner(null)}
      >
        <X className="h-3 w-3" />
      </IconButton>
    </div>
  );
});

interface ActiveBottomTaskComposerProps extends BottomTaskComposerProps {
  composerRootRef: MutableRefObject<HTMLDivElement | null>;
  pendingLaunchByThreadRef: MutableRefObject<Map<string, string>>;
  cancelledLaunchIdsRef: MutableRefObject<Set<string>>;
  uploadedAttachmentsByNodeIdRef: MutableRefObject<Map<string, MessageAttachmentItem>>;
  onRetryPrompt: (info: SubmittedPrompt) => void;
}

const ActiveBottomTaskComposer = memo(function ActiveBottomTaskComposer({
  onFocusNode,
  getViewportCenter,
  composerRootRef,
  pendingLaunchByThreadRef,
  cancelledLaunchIdsRef,
  uploadedAttachmentsByNodeIdRef,
  onRetryPrompt,
}: ActiveBottomTaskComposerProps) {
  const activeCanvasId = useCanvasStore((s) => s.activeCanvasId);
  const activeFolderId = useCanvasStore((s) => s.activeFolderId);
  const activeFolderName = useCanvasStore((s) => s.activeFolderName);
  const activeFolderCanEdit = useCanvasStore((s) => s.activeFolderCanEdit);
  const canEditActiveCanvas = useCanvasStore((s) => s.canEditActiveCanvas);
  const activeCanvasOwnerName = useCanvasStore((s) => s.activeCanvasOwnerName);
  const activeCanvasPendingRequestId = useCanvasStore((s) => s.activeCanvasPendingRequestId);
  const activeCanvasTitle = useCanvasStore(
    (s) => s.canvases.find((c) => c.id === s.activeCanvasId)?.title || '当前画布',
  );
  const setReceptionOpen = useCanvasStore((s) => s.setReceptionOpen);
  const threads = useCanvasStore((s) => s.threads);
  const updateThreadTitle = useCanvasStore((s) => s.updateThreadTitle);
  const addNode = useCanvasStore((s) => s.addNode);
  const openRequestEditModal = useRequestEditModalStore((s) => s.openRequestEditModal);

  // Gated on graphMetaVersion so 60–120Hz node dragging causes 0 loops & 0 re-renders
  const catalogCacheRef = useRef<{ ver: number; sig: string }>({ ver: -1, sig: '' });
  const nodeCatalogSig = useCanvasStore(
    useCallback((s) => {
      if (catalogCacheRef.current.ver === s.graphMetaVersion) {
        return catalogCacheRef.current.sig;
      }
      let sig = '';
      for (const n of s.nodes) {
        if (n.hidden) continue;
        if (n.type === 'mediaNode') {
          const thumb = n.data.output?.thumbnail_url || '';
          const url = n.data.output?.url || '';
          const txt = String(n.data.output?.text || n.data.prompt || '');
          sig += `M:${n.id}:${n.selected ? 1 : 0}:${n.data.modality}:${n.data.title}:${thumb}:${url}:${txt.length}:${txt.slice(0, 120)}:${composerFactsKey(n)}|`;
        } else if (n.type === 'groupNode') {
          const members = (n.data.memberNodeIds ?? []).join(',');
          sig += `G:${n.id}:${n.selected ? 1 : 0}:${n.data.title}:${n.data.color ?? 'slate'}:${members}|`;
        }
      }
      catalogCacheRef.current = { ver: s.graphMetaVersion, sig };
      return sig;
    }, []),
  );

  const agentModel = usePreferencesStore((s) => s.agentModel);
  const setAgentModel = usePreferencesStore((s) => s.setAgentModel);
  const agentThinkingEffort = usePreferencesStore((s) => s.agentThinkingEffort);
  const setAgentThinkingEffort = usePreferencesStore((s) => s.setAgentThinkingEffort);
  const agentWebSearch = usePreferencesStore((s) => s.agentWebSearch);
  const setAgentWebSearch = usePreferencesStore((s) => s.setAgentWebSearch);
  const mediaQualityTier = usePreferencesStore((s) => s.mediaQualityTier);
  const setMediaQualityTier = usePreferencesStore((s) => s.setMediaQualityTier);

  // Shared draft across Bottom Command Bar & Right Agent Panel (Ctrl+J)
  const composerDraft = useRuntimeStore((s) => s.composerDraft);
  const setComposerDraft = useRuntimeStore((s) => s.setComposerDraft);

  const composerBanner = useRuntimeStore((s) => s.composerBanner);
  const memorySavedBanner = useRuntimeStore((s) => s.memorySavedBanner);
  const setMemorySavedBanner = useRuntimeStore((s) => s.setMemorySavedBanner);
  const floatingAgentCard = useRuntimeStore((s) => s.floatingAgentCard);
  const dismissFloatingAgentCard = useRuntimeStore((s) => s.dismissFloatingAgentCard);
  const setFloatingAgentCard = useRuntimeStore((s) => s.setFloatingAgentCard);
  const waitingApprovalMinimized = useRuntimeStore((s) => s.waitingApprovalMinimized);
  const setWaitingApprovalMinimized = useRuntimeStore((s) => s.setWaitingApprovalMinimized);
  const rememberPrompt = useRuntimeStore((s) => s.rememberPrompt);
  const setPendingByokAction = useRuntimeStore((s) => s.setPendingByokAction);
  const providerStatus = useRuntimeStore((s) => s.providerStatus);

  const pendingConfirmations = useRuntimeStore((s) => s.pendingConfirmations);
  const confirmingRequestIds = useRuntimeStore((s) => s.confirmingRequestIds);
  const setConfirmingRequest = useRuntimeStore((s) => s.setConfirmingRequest);
  const setPendingConfirmationError = useRuntimeStore((s) => s.setPendingConfirmationError);
  const resolvePendingConfirmation = useRuntimeStore((s) => s.resolvePendingConfirmation);
  const taskBoard = useRuntimeStore((s) => s.taskBoard);
  const activeRunId = useRuntimeStore((s) => s.activeRunId);
  const activeRunStatus = useRuntimeStore((s) => s.activeRunStatus);
  const activeRunsByThread = useRuntimeStore((s) => s.activeRunsByThread);
  const setActiveRun = useRuntimeStore((s) => s.setActiveRun);
  const startThreadStreaming = useRuntimeStore((s) => s.startThreadStreaming);
  const clearThreadStreaming = useRuntimeStore((s) => s.clearThreadStreaming);
  const clearThreadSuggestions = useRuntimeStore((s) => s.clearThreadSuggestions);
  const markRunMessagesReverted = useRuntimeStore((s) => s.markRunMessagesReverted);
  const appendThreadMessage = useRuntimeStore((s) => s.appendThreadMessage);
  const reconcileUserMessageId = useRuntimeStore((s) => s.reconcileUserMessageId);
  const setNodeRuntime = useRuntimeStore((s) => s.setNodeRuntime);
  const openSettingsModal = useRuntimeStore((s) => s.openSettingsModal);
  const openFullscreenNode = useRuntimeStore((s) => s.openFullscreenNode);
  const openLibraryDrawer = useRuntimeStore((s) => s.openLibraryDrawer);
  const openCharacterModal = useRuntimeStore((s) => s.openCharacterModal);
  const showToast = useRuntimeStore((s) => s.showToast);

  const composerRefNodeIds = useRuntimeStore((s) => s.composerRefNodeIds);
  const composerMentionLinkedNodeIds = useRuntimeStore((s) => s.composerMentionLinkedNodeIds);
  const composerStyleRefs = useRuntimeStore((s) => s.composerStyleRefs);
  const excludedSelectedIds = useRuntimeStore((s) => s.excludedSelectedIds);
  const setComposerRefNodes = useRuntimeStore((s) => s.setComposerRefNodes);
  const removeComposerRefNode = useRuntimeStore((s) => s.removeComposerRefNode);
  const clearComposerRefNodes = useRuntimeStore((s) => s.clearComposerRefNodes);
  const removeComposerStyleRef = useRuntimeStore((s) => s.removeComposerStyleRef);
  const clearComposerStyleRefs = useRuntimeStore((s) => s.clearComposerStyleRefs);
  const addComposerMentionLinkedNode = useRuntimeStore((s) => s.addComposerMentionLinkedNode);
  const removeComposerMentionLinkedNode = useRuntimeStore((s) => s.removeComposerMentionLinkedNode);
  const excludeSelectedNodeId = useRuntimeStore((s) => s.excludeSelectedNodeId);
  const includeSelectedNodeId = useRuntimeStore((s) => s.includeSelectedNodeId);
  const clearExcludedSelectedIds = useRuntimeStore((s) => s.clearExcludedSelectedIds);
  const pruneExcludedSelectedIds = useRuntimeStore((s) => s.pruneExcludedSelectedIds);
  const canvasToolMode = useRuntimeStore((s) => s.canvasToolMode);
  const setCanvasToolMode = useRuntimeStore((s) => s.setCanvasToolMode);
  const setComposerBanner = useRuntimeStore((s) => s.setComposerBanner);
  const pointAnchor = useRuntimeStore((s) => s.pointAnchor);
  const setPointAnchor = useRuntimeStore((s) => s.setPointAnchor);

  const composerExpandTick = useRuntimeStore((s) => s.composerExpandTick);

  const [expanded, setExpanded] = useState(false);
  const [atMatch, setAtMatch] = useState<AtMentionMatch | null>(null);
  const [atActiveIdx, setAtActiveIdx] = useState(0);
  const [hashMatch, setHashMatch] = useState<HashStyleMatch | null>(null);
  const [slashDismissedForDraft, setSlashDismissedForDraft] = useState<string | null>(null);
  const [slashActiveIdx, setSlashActiveIdx] = useState(0);
  const [plusPopoverOpen, setPlusPopoverOpen] = useState(false);
  const [modelPopoverOpen, setModelPopoverOpen] = useState(false);
  const [thinkingPopoverOpen, setThinkingPopoverOpen] = useState(false);
  const [mediaTierPopoverOpen, setMediaTierPopoverOpen] = useState(false);
  const [genModePopoverOpen, setGenModePopoverOpen] = useState(false);
  const [uploadingCount, setUploadingCount] = useState(0);
  const [dragOverComposer, setDragOverComposer] = useState(false);
  const [dismissedLiveKeys, setDismissedLiveKeys] = useState<Record<string, boolean>>({});
  const [approvingRunId, setApprovingRunId] = useState<string | null>(null);
  const [rejectingRunId, setRejectingRunId] = useState<string | null>(null);
  const confirmingRequestId = Object.keys(confirmingRequestIds)[0] ?? null;
  const [revertingRunId, setRevertingRunId] = useState<string | null>(null);
  const [stoppingRun, setStoppingRun] = useState(false);
  const [downloadingActionKey, setDownloadingActionKey] = useState<string | null>(null);
  const [submittingSendCount, setSubmittingSendCount] = useState(0);
  const isSubmittingSend = submittingSendCount > 0;

  const inputRef = useRef<HTMLTextAreaElement | null>(null);
  const styleMenuRef = useRef<StyleMentionMenuHandle | null>(null);
  const fileUploadInputRef = useRef<HTMLInputElement | null>(null);
  const plusMenuRef = useRef<HTMLDivElement | null>(null);
  const modelMenuRef = useRef<HTMLDivElement | null>(null);
  const thinkingMenuRef = useRef<HTMLDivElement | null>(null);
  const mediaTierMenuRef = useRef<HTMLDivElement | null>(null);
  const mentionLinkedNodesRef = useRef<Map<string, string>>(new Map());
  const mentionedCharacterIdsRef = useRef<Map<string, string>>(new Map());

  useEffect(() => {
    mentionLinkedNodesRef.current.clear();
    mentionedCharacterIdsRef.current.clear();
    setDismissedLiveKeys({});
    setPlusPopoverOpen(false);
    setModelPopoverOpen(false);
    setThinkingPopoverOpen(false);
    setMediaTierPopoverOpen(false);
    setGenModePopoverOpen(false);
  }, [activeCanvasId]);

  const setText = useCallback(
    (next: string | ((prev: string) => string)) => {
      const resolved =
        typeof next === 'function' ? next(useRuntimeStore.getState().composerDraft) : next;
      setComposerDraft(resolved);
    },
    [setComposerDraft],
  );

  const { dictating, toggleDictation, stopDictation } = useVoiceAsr({
    onTranscript: (nextVal) => setComposerDraft(nextVal),
    getCurrentText: () => useRuntimeStore.getState().composerDraft,
    onStarted: () => setExpanded(true),
    unsupportedMessage: '当前浏览器不支持本地听写，请使用 Chrome / Edge 或直接输入文字',
  });

  // Length/newline-gated textarea auto-resize (single row 24px by default, grows up to 120px)
  const prevDraftLenRef = useRef(0);
  const prevDraftNewlinesRef = useRef(0);
  const wasExpandedRef = useRef(expanded);

  useEffect(() => {
    if (!expanded) {
      wasExpandedRef.current = false;
      return;
    }
    const el = inputRef.current;
    if (!el) return;
    const len = composerDraft.length;
    let newlines = 0;
    for (let i = 0; i < len; i += 1) {
      if (composerDraft.charCodeAt(i) === 10) newlines += 1;
    }
    const justExpanded = !wasExpandedRef.current;
    wasExpandedRef.current = true;
    const shrank = len < prevDraftLenRef.current;
    const newlinesChanged = newlines !== prevDraftNewlinesRef.current;
    prevDraftLenRef.current = len;
    prevDraftNewlinesRef.current = newlines;

    const prevScroll = el.scrollTop;
    if (justExpanded || shrank || newlinesChanged) {
      el.style.height = '24px';
    }
    const targetH = Math.min(el.scrollHeight, 120);
    if (el.style.height !== `${targetH}px`) {
      el.style.height = `${targetH}px`;
    }
    el.scrollTop = prevScroll;
  }, [composerDraft, expanded]);

  useEscapeLayer(
    Boolean(
      plusPopoverOpen ||
        modelPopoverOpen ||
        thinkingPopoverOpen ||
        mediaTierPopoverOpen ||
        genModePopoverOpen,
    ),
    () => {
      setPlusPopoverOpen(false);
      setModelPopoverOpen(false);
      setThinkingPopoverOpen(false);
      setMediaTierPopoverOpen(false);
      setGenModePopoverOpen(false);
      return true;
    },
    LAYERS.INLINE_POPOVER,
  );

  useEffect(() => {
    warmStyleMentionCache();
  }, []);

  useEffect(() => {
    if (expanded) {
      requestAnimationFrame(() => {
        const el = inputRef.current;
        if (el) {
          const m = detectAtMentionAtCursor(el.value, el.selectionStart, mentionSourcesRef.current);
          setAtMatch(m);
          setHashMatch(m ? null : detectHashStyleAtCursor(el.value, el.selectionStart));
        }
      });
    }
  }, [expanded]);

  useEscapeLayer(
    expanded && canvasToolMode !== 'annotate',
    () => {
      if (useRuntimeStore.getState().refPickSession) return false;
      stopDictation();
      setExpanded(false);
      setAtMatch(null);
      setHashMatch(null);
      return true;
    },
    LAYERS.CANVAS_FLOATING,
  );

  // Outside click handling for inline menus and expanded command bar
  const hasOutsideClickWatcher = Boolean(
    expanded ||
      atMatch ||
      hashMatch ||
      plusPopoverOpen ||
      modelPopoverOpen ||
      thinkingPopoverOpen ||
      mediaTierPopoverOpen ||
      genModePopoverOpen,
  );
  const outsideStateRef = useRef({
    plusPopoverOpen,
    modelPopoverOpen,
    thinkingPopoverOpen,
    mediaTierPopoverOpen,
    dictating,
  });
  outsideStateRef.current = {
    plusPopoverOpen,
    modelPopoverOpen,
    thinkingPopoverOpen,
    mediaTierPopoverOpen,
    dictating,
  };

  useEffect(() => {
    if (!hasOutsideClickWatcher) return;
    const onDown = (e: PointerEvent) => {
      const target = e.target as Node | null;
      if (!target) return;
      const st = outsideStateRef.current;
      if (st.plusPopoverOpen && plusMenuRef.current && !plusMenuRef.current.contains(target)) {
        setPlusPopoverOpen(false);
      }
      if (st.modelPopoverOpen && modelMenuRef.current && !modelMenuRef.current.contains(target)) {
        setModelPopoverOpen(false);
      }
      if (
        st.thinkingPopoverOpen &&
        thinkingMenuRef.current &&
        !thinkingMenuRef.current.contains(target)
      ) {
        setThinkingPopoverOpen(false);
      }
      if (
        st.mediaTierPopoverOpen &&
        mediaTierMenuRef.current &&
        !mediaTierMenuRef.current.contains(target)
      ) {
        setMediaTierPopoverOpen(false);
      }
      if (composerRootRef.current && !composerRootRef.current.contains(target)) {
        setAtMatch(null);
        setHashMatch(null);
        setModelPopoverOpen(false);
        setThinkingPopoverOpen(false);
        setMediaTierPopoverOpen(false);
        setGenModePopoverOpen(false);
        if (!st.dictating && !useRuntimeStore.getState().refPickSession) {
          setExpanded(false);
        }
      }
    };
    window.addEventListener('pointerdown', onDown, true);
    return () => {
      window.removeEventListener('pointerdown', onDown, true);
    };
  }, [composerRootRef, hasOutsideClickWatcher]);

  const {
    nodesById,
    nodesByTitle,
    allMentionableNodes,
    selectedCanvasIds,
    ambientSelectedIds,
    refItems,
  } = useMemo(() => {
    void nodeCatalogSig;
    const allNodes = useCanvasStore.getState().nodes;
    const byId = new Map<string, LumenNode>();
    const byTitle = new Map<string, LumenNode>();
    const mentionable: LumenNode[] = [];
    const selectedIds: string[] = [];

    for (const n of allNodes) {
      if (n.hidden) continue;
      if (n.type === 'mediaNode' || n.type === 'groupNode') {
        byId.set(n.id, n);
        if (n.data.title) byTitle.set(n.data.title, n);
        mentionable.push(n);
        if (n.selected) selectedIds.push(n.id);
      }
    }

    const excludedSet = new Set(excludedSelectedIds);
    const explicitSet = new Set(composerRefNodeIds);
    const ambientIds = selectedIds.filter((id) => !excludedSet.has(id) && !explicitSet.has(id));
    const orderedIds = Array.from(new Set(composerRefNodeIds));
    const items: ComposerRefItem[] = [];
    for (const nid of orderedIds) {
      const nd = byId.get(nid);
      if (!nd) continue;
      if (nd.type === 'groupNode') {
        items.push({
          id: nd.id,
          title: nd.data.title || '新建组',
          modality: 'text',
          isGroup: true,
          thumb: '',
          textPreview: `包含 ${(nd.data.memberNodeIds ?? []).length} 个节点`,
        });
      } else {
        const mediaUrl = nd.data.output?.url || '';
        const rawThumb = nd.data.output?.thumbnail_url || '';
        const previewUrl =
          nd.data.modality === 'video' ? mediaUrl || rawThumb : rawThumb || mediaUrl;
        const videoPoster =
          nd.data.modality === 'video' && rawThumb && rawThumb !== mediaUrl
            ? rawThumb
            : undefined;
        items.push({
          id: nd.id,
          title: nd.data.title || nd.data.modality,
          modality: nd.data.modality,
          thumb: previewUrl,
          poster: videoPoster,
          textPreview: String(nd.data.output?.text || nd.data.prompt || ''),
        });
      }
    }

    return {
      nodesById: byId,
      nodesByTitle: byTitle,
      allMentionableNodes: mentionable,
      selectedCanvasIds: selectedIds,
      ambientSelectedIds: ambientIds,
      refItems: items,
    };
  }, [nodeCatalogSig, composerRefNodeIds, excludedSelectedIds]);

  useEffect(() => {
    pruneExcludedSelectedIds(selectedCanvasIds);
  }, [pruneExcludedSelectedIds, selectedCanvasIds]);

  const folderCharacterCards = useCanvasStore((s) => s.folderCharacterCards);
  const canvasCharacterCards = useCanvasStore((s) => s.canvasCharacterCards);
  const mergedCharacterCards = useMemo(
    () => mergeActiveCharacterCards(folderCharacterCards, canvasCharacterCards),
    [folderCharacterCards, canvasCharacterCards],
  );
  const mentionSourcesRef = useRef({
    nodes: allMentionableNodes,
    characterCards: mergedCharacterCards,
  });
  mentionSourcesRef.current = {
    nodes: allMentionableNodes,
    characterCards: mergedCharacterCards,
  };
  const pendingComposerInsertText = useRuntimeStore((s) => s.pendingComposerInsertText);
  const consumePendingComposerInsert = useRuntimeStore((s) => s.consumePendingComposerInsert);

  useEffect(() => {
    if (!pendingComposerInsertText || !canEditActiveCanvas) return;
    const snippet = consumePendingComposerInsert();
    if (!snippet) return;
    setExpanded(true);
    setText((prev) => {
      const cleanPrev = prev.replace(/\s+$/, '');
      return cleanPrev ? `${cleanPrev} ${snippet.trim()} ` : `${snippet.trim()} `;
    });
    requestAnimationFrame(() => {
      const el = inputRef.current;
      if (el) {
        el.focus();
        const len = el.value.length;
        el.setSelectionRange(len, len);
      }
    });
  }, [canEditActiveCanvas, consumePendingComposerInsert, pendingComposerInsertText, setText]);

  const mentionCandidates = useMemo(() => {
    if (!atMatch) return [];
    return buildAtMentionCandidates(allMentionableNodes, atMatch.query, {
      characterCards: mergedCharacterCards,
    });
  }, [allMentionableNodes, atMatch, mergedCharacterCards]);

  // React to '/' hotkey expand (only when tick increments after mount, never on drawer close remount)
  const lastHandledExpandTickRef = useRef(composerExpandTick);
  useEffect(() => {
    if (composerExpandTick <= lastHandledExpandTickRef.current) return;
    lastHandledExpandTickRef.current = composerExpandTick;
    if (!useCanvasStore.getState().canEditActiveCanvas) return;
    if (!useCanvasStore.getState().receptionOpen) {
      setExpanded(true);
      requestAnimationFrame(() => inputRef.current?.focus());
    }
  }, [composerExpandTick]);

  useEffect(() => {
    if (!canEditActiveCanvas) {
      stopDictation({ discardPending: true });
      clearComposerStyleRefs();
      setExpanded(false);
      setPlusPopoverOpen(false);
      setModelPopoverOpen(false);
      setThinkingPopoverOpen(false);
      setMediaTierPopoverOpen(false);
      setGenModePopoverOpen(false);
      setAtMatch(null);
      setHashMatch(null);
    }
  }, [canEditActiveCanvas, clearComposerStyleRefs, stopDictation]);

  const activeThreadId = useCanvasStore((s) => s.activeThreadId);
  const setActiveThreadId = useCanvasStore((s) => s.setActiveThreadId);

  const receptionThread = useMemo(
    () => threads.find((th) => th.role === 'reception_desk') ?? threads[0],
    [threads],
  );

  const validActiveThreadId = useMemo(
    () =>
      activeThreadId && threads.some((th) => th.id === activeThreadId) ? activeThreadId : '',
    [activeThreadId, threads],
  );

  // Subscribe only to active streaming thread keys (primitive string — 0 re-renders on token deltas)
  const streamingThreadIdsKey = useChatStreamStore((s) =>
    Object.keys(s.streamingByThread).sort().join(','),
  );

  // Resolve whichever thread actually owns the active stream / active run; when idle, respect activeThreadId!
  const effectiveRunThreadId = useMemo(() => {
    const streamingIds = streamingThreadIdsKey ? streamingThreadIdsKey.split(',') : [];
    const hasStream = (tid: string) => streamingIds.includes(tid);
    if (
      validActiveThreadId &&
      (activeRunsByThread[validActiveThreadId] || hasStream(validActiveThreadId))
    ) {
      return validActiveThreadId;
    }
    if (
      receptionThread &&
      (activeRunsByThread[receptionThread.id] || hasStream(receptionThread.id))
    ) {
      return receptionThread.id;
    }
    const activeEntries = Object.entries(activeRunsByThread);
    if (activeEntries.length > 0) {
      return activeEntries[activeEntries.length - 1][0];
    }
    if (streamingIds.length > 0) {
      return streamingIds[streamingIds.length - 1];
    }
    return validActiveThreadId || receptionThread?.id || '';
  }, [activeRunsByThread, receptionThread, streamingThreadIdsKey, validActiveThreadId]);

  const effectiveRunThreadIdRef = useRef(effectiveRunThreadId);
  effectiveRunThreadIdRef.current = effectiveRunThreadId;

  const getCurrentThreadMessages = useCallback(() => {
    const tid = effectiveRunThreadIdRef.current;
    return tid ? (useRuntimeStore.getState().messagesByThread[tid] ?? []) : [];
  }, []);
  const applyPromptHistoryValue = useCallback(
    (nextText: string) => {
      setText(nextText);
      setAtMatch(null);
      setHashMatch(null);
      setSlashDismissedForDraft(nextText || null);
    },
    [setText],
  );
  const getComposerTextarea = useCallback(() => inputRef.current, []);
  const { handleHistoryKeyDown: handlePromptHistoryKeyDown, resetHistory: resetPromptHistory } =
    usePromptHistory({
      getMessages: getCurrentThreadMessages,
      scopeKey: `${activeCanvasId}:${effectiveRunThreadId}`,
      value: composerDraft,
      onApplyValue: applyPromptHistoryValue,
      getTextarea: getComposerTextarea,
    });

  const firstAmbientTitle = useMemo(() => {
    if (ambientSelectedIds.length === 0) return '';
    const nd = nodesById.get(ambientSelectedIds[0]);
    return nd?.data.title?.trim() || '画布节点';
  }, [ambientSelectedIds, nodesById]);

  const ambientSummaryLabel = useMemo(() => {
    const total = ambientSelectedIds.length;
    if (total === 0) return '';
    if (total === 1) return `已选 1 项：${firstAmbientTitle}`;
    const counts = { text: 0, image: 0, video: 0, audio: 0, group: 0 };
    for (const id of ambientSelectedIds) {
      const nd = nodesById.get(id);
      if (!nd) continue;
      if (nd.type === 'groupNode') counts.group += 1;
      else counts[nd.data.modality] = (counts[nd.data.modality] ?? 0) + 1;
    }
    const parts: string[] = [];
    if (counts.text > 0) parts.push(`${counts.text}文本`);
    if (counts.image > 0) parts.push(`${counts.image}图片`);
    if (counts.video > 0) parts.push(`${counts.video}视频`);
    if (counts.audio > 0) parts.push(`${counts.audio}音频`);
    if (counts.group > 0) parts.push(`${counts.group}编组`);
    return parts.length > 0 ? `已选 ${total} 项（${parts.join(' · ')}）` : `已选 ${total} 项`;
  }, [ambientSelectedIds, firstAmbientTitle, nodesById]);

  const handlePromoteAmbientToRefs = useCallback(
    (e: React.MouseEvent) => {
      e.stopPropagation();
      if (ambientSelectedIds.length === 0) return;
      setComposerRefNodes(Array.from(new Set([...composerRefNodeIds, ...ambientSelectedIds])));
    },
    [ambientSelectedIds, composerRefNodeIds, setComposerRefNodes],
  );

  const handleDismissAmbientSelection = useCallback(
    (e: React.MouseEvent) => {
      e.stopPropagation();
      if (ambientSelectedIds.length === 0) return;
      for (const id of ambientSelectedIds) {
        excludeSelectedNodeId(id);
      }
      useCanvasStore.getState().onNodesChange(
        ambientSelectedIds.map((id) => ({ id, type: 'select' as const, selected: false })),
      );
    },
    [ambientSelectedIds, excludeSelectedNodeId],
  );

  const hasComposerClearable =
    composerDraft.length > 0 ||
    refItems.length > 0 ||
    composerStyleRefs.length > 0 ||
    Boolean(pointAnchor);

  const handleClearComposer = useCallback(() => {
    stopDictation({ discardPending: true });
    resetPromptHistory();
    setText('');
    clearComposerRefNodes();
    clearComposerStyleRefs();
    selectedCanvasIds.forEach(excludeSelectedNodeId);
    setPointAnchor(null);
    setAtMatch(null);
    setHashMatch(null);
    setSlashDismissedForDraft(null);
    mentionLinkedNodesRef.current.clear();
    mentionedCharacterIdsRef.current.clear();
    uploadedAttachmentsByNodeIdRef.current.clear();
    requestAnimationFrame(() => {
      inputRef.current?.focus();
    });
  }, [
    clearComposerRefNodes,
    clearComposerStyleRefs,
    excludeSelectedNodeId,
    resetPromptHistory,
    selectedCanvasIds,
    setPointAnchor,
    setText,
    stopDictation,
  ]);

  // Subscribe strictly to the single effective thread's stream state (never the whole map)
  const activeStream = useChatStreamStore((s) =>
    effectiveRunThreadId ? s.streamingByThread[effectiveRunThreadId] : undefined,
  );
  const receptionRunInfo = effectiveRunThreadId
    ? activeRunsByThread[effectiveRunThreadId]
    : undefined;
  const effectiveRunId = receptionRunInfo?.runId || activeRunId || activeStream?.runId || null;
  const effectiveRunStatus =
    receptionRunInfo?.status || activeRunStatus || (activeStream ? 'running' : null);

  const liveDismissKey = effectiveRunId || effectiveRunThreadId || '__live__';
  const hasActualLiveRun = Boolean(
    activeStream ||
      (effectiveRunId &&
        (effectiveRunStatus === 'running' ||
          effectiveRunStatus === 'planning' ||
          effectiveRunStatus === 'waiting_generation')),
  );
  const showFloatingProgressPill = hasActualLiveRun && !dismissedLiveKeys[liveDismissKey];

  useEffect(() => {
    if (liveDismissKey === 'pending' && hasActualLiveRun) return;
    setDismissedLiveKeys((prev) => {
      if (!prev.pending && (!hasActualLiveRun ? !prev.__live__ : true)) {
        return prev;
      }
      const next = { ...prev };
      delete next.pending;
      if (!hasActualLiveRun) {
        delete next.__live__;
      }
      return next;
    });
  }, [liveDismissKey, hasActualLiveRun]);

  const pendingDeleteConfirms = useMemo(
    () =>
      pendingConfirmations.filter(
        (c) => c.status === 'pending' || c.status === 'executing',
      ),
    [pendingConfirmations],
  );

  const approvalRunId =
    effectiveRunStatus === 'waiting_approval' && effectiveRunId
      ? effectiveRunId
      : (!effectiveRunStatus || effectiveRunStatus === 'waiting_approval') &&
          composerBanner?.kind === 'waiting_approval'
        ? composerBanner.runId
        : null;

  const approvalTitles = useMemo(() => {
    if (composerBanner?.kind === 'waiting_approval' && composerBanner.titles.length > 0) {
      return composerBanner.titles;
    }
    return taskBoard
      .filter(
        (t) =>
          t.status === 'pending' &&
          !t.supersededUnapproved &&
          (!approvalRunId || !t.runId || t.runId === approvalRunId),
      )
      .map((t) => t.title);
  }, [approvalRunId, composerBanner, taskBoard]);

  const liveProgressText = useMemo(() => {
    if (!hasActualLiveRun) return '';
    if (effectiveRunStatus === 'waiting_generation' || activeStream?.waitingGeneration) {
      const titles =
        activeStream?.waitingGeneration?.titles ??
        (composerBanner?.kind === 'waiting_generation' ? composerBanner.titles : []);
      return titles.length > 0
        ? `等待节点生成完成后继续审片（${titles.slice(0, 2).join('、')}${titles.length > 2 ? ` 等 ${titles.length} 项` : ''}）`
        : '等待节点生成完成后继续审片…';
    }
    if (activeStream && activeStream.steps.length > 0) {
      const runningStep = [...activeStream.steps].reverse().find((s) => s.status === 'running');
      if (runningStep?.tool === 'mcp_call') {
        return runningStep.summary || '正在调用外部连接器...';
      }
      const latestStep = runningStep ?? activeStream.steps[activeStream.steps.length - 1];
      if (latestStep?.summary) {
        return latestStep.summary;
      }
    }
    if (activeStream?.text?.trim()) {
      const cleanLines = activeStream.text
        .trim()
        .split('\n')
        .map((l) => l.trim())
        .filter(Boolean);
      const lastLine = cleanLines[cleanLines.length - 1] ?? activeStream.text.trim();
      return lastLine.length > 58 ? `${lastLine.slice(0, 58)}…` : lastLine;
    }
    if (activeStream?.thinking?.trim()) {
      const lines = activeStream.thinking
        .trim()
        .split('\n')
        .map((l) => l.trim())
        .filter(Boolean);
      const snippet = lines[lines.length - 1] ?? activeStream.thinking.trim();
      return `思考中：${snippet.length > 52 ? `${snippet.slice(0, 52)}…` : snippet}`;
    }
    if (composerBanner?.kind === 'delivered') {
      return composerBanner.agentText;
    }
    return '正在理解需求并规划画布步骤…';
  }, [activeStream, composerBanner, effectiveRunStatus, hasActualLiveRun]);

  // Bi-directional sync: if user deletes `@Title` from draft text, remove auto-linked ref chip
  useEffect(() => {
    const curLinkedIds = useRuntimeStore.getState().composerMentionLinkedNodeIds;
    if (curLinkedIds.length > 0) {
      const idsByTitle = new Map<string, string[]>();
      for (const nid of curLinkedIds) {
        const rawTitle =
          mentionLinkedNodesRef.current.get(nid) ?? nodesById.get(nid)?.data.title ?? '';
        const clean = rawTitle.replace(/^@+/, '').trim();
        if (!clean) continue;
        const arr = idsByTitle.get(clean) ?? [];
        arr.push(nid);
        idsByTitle.set(clean, arr);
      }
      const curRefs = useRuntimeStore.getState().composerRefNodeIds;
      for (const [cleanTitle, linkedIds] of idsByTitle.entries()) {
        const remainingOccurrences = countMentionOccurrences(composerDraft, cleanTitle);
        while (linkedIds.length > remainingOccurrences) {
          const removedId = linkedIds.pop();
          if (!removedId) break;
          mentionLinkedNodesRef.current.delete(removedId);
          removeComposerMentionLinkedNode(removedId);
          if (curRefs.includes(removedId)) {
            removeComposerRefNode(removedId);
          }
        }
      }
    }
    if (mentionedCharacterIdsRef.current.size > 0) {
      for (const [cid, cname] of Array.from(mentionedCharacterIdsRef.current.entries())) {
        if (countMentionOccurrences(composerDraft, cname) === 0) {
          mentionedCharacterIdsRef.current.delete(cid);
        }
      }
    }
  }, [
    composerDraft,
    composerMentionLinkedNodeIds,
    nodesById,
    removeComposerMentionLinkedNode,
    removeComposerRefNode,
  ]);

  useEffect(() => {
    if (mentionLinkedNodesRef.current.size === 0) return;
    const refSet = new Set(composerRefNodeIds);
    for (const nid of Array.from(mentionLinkedNodesRef.current.keys())) {
      if (!refSet.has(nid)) {
        mentionLinkedNodesRef.current.delete(nid);
      }
    }
  }, [composerRefNodeIds]);

  const handleRemoveRef = useCallback(
    (nodeId: string) => {
      const linkedTitle =
        mentionLinkedNodesRef.current.get(nodeId) ?? nodesById.get(nodeId)?.data.title ?? '';
      mentionLinkedNodesRef.current.delete(nodeId);
      removeComposerMentionLinkedNode(nodeId);
      const isTimelineTarget = useRuntimeStore.getState().timelineTarget?.nodeId === nodeId;
      if (isTimelineTarget) {
        useRuntimeStore.getState().showToast('已移除精剪目标。如需继续，请从剪辑台重新选择', 'info');
      }
      removeComposerRefNode(nodeId);
      if (linkedTitle && !isTimelineTarget) {
        const curDraft = useRuntimeStore.getState().composerDraft;
        const nextDraft = stripSingleMentionTokenFromText(curDraft, linkedTitle);
        if (nextDraft !== curDraft) {
          setComposerDraft(nextDraft);
        }
      }
      if (selectedCanvasIds.includes(nodeId)) {
        excludeSelectedNodeId(nodeId);
      }
    },
    [
      excludeSelectedNodeId,
      nodesById,
      removeComposerMentionLinkedNode,
      removeComposerRefNode,
      selectedCanvasIds,
      setComposerDraft,
    ],
  );

  const handleSelectMentionNode = useCallback(
    (item: AtMentionCandidate) => {
      if (!atMatch) return;
      if (item.kind === 'character') {
        const cardName = (item.card.name || '角色').replace(/^@+/, '').trim();
        const { nextText, nextCaret } = spliceAtMention(composerDraft, atMatch, cardName);
        if (item.card.id) {
          mentionedCharacterIdsRef.current.set(item.card.id, cardName);
        }
        setText(nextText);
        setAtMatch(null);
        setAtActiveIdx(0);
        requestAnimationFrame(() => {
          const el = inputRef.current;
          if (el) {
            el.focus();
            el.setSelectionRange(nextCaret, nextCaret);
          }
        });
        return;
      }
      const nd = item.node;
      const mentionTitle = (nd.data.title || '节点').replace(/^@+/, '').trim();
      const { nextText, nextCaret } = spliceAtMention(composerDraft, atMatch, mentionTitle);
      mentionLinkedNodesRef.current.set(nd.id, mentionTitle);
      setText(nextText);
      if (!composerRefNodeIds.includes(nd.id)) {
        setComposerRefNodes([...composerRefNodeIds, nd.id]);
      }
      addComposerMentionLinkedNode(nd.id);
      includeSelectedNodeId(nd.id);
      setAtMatch(null);
      setAtActiveIdx(0);
      requestAnimationFrame(() => {
        const el = inputRef.current;
        if (el) {
          el.focus();
          el.setSelectionRange(nextCaret, nextCaret);
        }
      });
    },
    [
      addComposerMentionLinkedNode,
      atMatch,
      composerDraft,
      composerRefNodeIds,
      includeSelectedNodeId,
      setComposerRefNodes,
      setText,
    ],
  );

  useEffect(() => {
    if (slashDismissedForDraft !== null && slashDismissedForDraft !== composerDraft) {
      setSlashDismissedForDraft(null);
    }
  }, [composerDraft, slashDismissedForDraft]);

  const isSlashDismissed =
    slashDismissedForDraft !== null && slashDismissedForDraft === composerDraft;

  const slashQuery = useMemo(() => {
    if (!canEditActiveCanvas || atMatch || hashMatch || isSlashDismissed) return null;
    return detectSlashCommandQuery(composerDraft);
  }, [atMatch, canEditActiveCanvas, composerDraft, hashMatch, isSlashDismissed]);

  const { copy, agentModels, thinkingLevels, qualityTiers } = useAgentOptions();
  const slashCandidates = useMemo(() => filterSlashCommands(slashQuery), [slashQuery, copy]);

  const handleSelectHashStyle = useCallback(
    (card: StyleCardItem) => {
      const res = useRuntimeStore.getState().attachComposerStyleRef({
        style_id: card.style_id,
        title: card.title,
        kind: card.kind,
        space_type: card.space_type,
        default_ratio: card.default_ratio ?? null,
      });
      if (res === 'limit') {
        showToast('单轮最多挂载 3 张风格/体裁参考卡', 'warning');
        return;
      }
      if (hashMatch) {
        const curDraft = useRuntimeStore.getState().composerDraft;
        const { nextText, nextCaret } = spliceHashStyleQuery(curDraft, hashMatch);
        setText(nextText);
        setHashMatch(null);
        requestAnimationFrame(() => {
          const el = inputRef.current;
          if (el) {
            el.focus();
            el.setSelectionRange(nextCaret, nextCaret);
          }
        });
      } else {
        setHashMatch(null);
      }
    },
    [hashMatch, setText, showToast],
  );

  const handleSelectSlashCommand = useCallback(
    (item: SlashCommandItem) => {
      setSlashDismissedForDraft(null);
      setSlashActiveIdx(0);
      setAtMatch(null);
      setHashMatch(null);
      applySlashDirectorCommand(item, {
        setText: (nextVal) => setComposerDraft(nextVal),
        focusInput: () => {
          const el = inputRef.current;
          if (el) {
            el.focus();
            const len = el.value.length;
            el.setSelectionRange(len, len);
          }
        },
        onCloseComposerIfTool: () => {
          setPlusPopoverOpen(false);
          setModelPopoverOpen(false);
          setThinkingPopoverOpen(false);
          setMediaTierPopoverOpen(false);
          setGenModePopoverOpen(false);
          setExpanded(false);
        },
      });
    },
    [setComposerDraft],
  );

  const handleStartCircleToAgent = useCallback(
    (e: React.MouseEvent) => {
      e.stopPropagation();
      if (!useCanvasStore.getState().canEditActiveCanvas) {
        showToast('当前画布为只读浏览模式', 'warning');
        return;
      }
      setAtMatch(null);
      setPlusPopoverOpen(false);
      setModelPopoverOpen(false);
      setThinkingPopoverOpen(false);
      setMediaTierPopoverOpen(false);
      setGenModePopoverOpen(false);
      setExpanded(false);
      setCanvasToolMode('annotate');
    },
    [setCanvasToolMode, showToast],
  );

  const submitTaskToReceptionRef = useRef<
    (
      rawMessage: string,
      opts?: {
        fromComposer?: boolean;
        bypassByok?: boolean;
        explicitNodeIds?: string[];
        explicitFocusedNodeIds?: string[];
        explicitAnchor?: { x: number; y: number } | null;
        explicitCharacterIds?: string[];
        explicitStyleRefs?: SelectedStyleRef[];
        explicitStyleCardIds?: string[];
        explicitStyleTitles?: string[];
        explicitCommentIds?: string[];
        explicitAnnotations?: Record<string, unknown>[];
        explicitAttachments?: MessageAttachmentItem[];
        explicitThreadId?: string;
      },
    ) => Promise<boolean>
  >(async () => false);

  const submitTaskToReception = async (
    rawMessage: string,
    opts?: {
      fromComposer?: boolean;
      bypassByok?: boolean;
      explicitNodeIds?: string[];
      explicitFocusedNodeIds?: string[];
      explicitAnchor?: { x: number; y: number } | null;
      explicitCharacterIds?: string[];
      explicitStyleRefs?: SelectedStyleRef[];
      explicitStyleCardIds?: string[];
      explicitStyleTitles?: string[];
      explicitCommentIds?: string[];
      explicitAnnotations?: Record<string, unknown>[];
      explicitAttachments?: MessageAttachmentItem[];
      explicitThreadId?: string;
    },
  ): Promise<boolean> => {
    const isFromComposer = Boolean(opts?.fromComposer);
    if (isFromComposer) {
      stopDictation({ discardPending: true });
    }
    if (!useCanvasStore.getState().canEditActiveCanvas) {
      showToast('当前画布为只读浏览模式', 'warning');
      return false;
    }
    const selIds = opts?.explicitNodeIds ?? (isFromComposer ? refItems.map((r) => r.id) : []);
    const selIdSet = new Set(selIds);
    const focusedIds = (
      opts?.explicitFocusedNodeIds !== undefined
        ? opts.explicitFocusedNodeIds
        : isFromComposer && opts?.explicitNodeIds === undefined
          ? ambientSelectedIds
          : []
    ).filter((id) => !selIdSet.has(id));
    const target = isFromComposer && !opts?.explicitNodeIds ? useRuntimeStore.getState().timelineTarget : undefined;
    const trimmedRaw = withTimelineTarget(rawMessage, target, selIds);
    if (target && !trimmedRaw) {
      showToast('请补充精剪指令', 'info');
      return false;
    }
    const clean =
      trimmedRaw ||
      (selIds.length === 1
        ? `基于参考素材「${nodesById.get(selIds[0])?.data.title || '参考素材'}」进行画布分析与创作`
        : selIds.length > 1
          ? `基于所选 ${selIds.length} 个参考素材进行画布分析与创作`
          : '');
    const submissionSession = getSessionGeneration();
    const originCanvasId = useCanvasStore.getState().activeCanvasId || activeCanvasId;
    if (!clean || !originCanvasId) return false;

    if (isStopCommand(clean)) {
      const stopTid =
        effectiveRunThreadId || validActiveThreadId || receptionThread?.id || '__default__';
      const rt = useRuntimeStore.getState();
      const targetRid = effectiveRunId && effectiveRunId !== 'pending' ? effectiveRunId : null;
      if (targetRid) {
        markRunTerminated(targetRid);
      }
      const pendingLaunchId = pendingLaunchByThreadRef.current.get(stopTid);
      if (pendingLaunchId) {
        cancelledLaunchIdsRef.current.add(pendingLaunchId);
        rt.markPendingLaunchCancelled(stopTid, pendingLaunchId);
      } else {
        rt.markPendingLaunchCancelled(stopTid);
      }
      clearThreadStreaming(stopTid);
      rt.clearQueuedSteers(stopTid);
      if (targetRid) {
        for (const [tid, st] of Object.entries(useChatStreamStore.getState().streamingByThread)) {
          if (st.runId === targetRid) {
            clearThreadStreaming(tid);
          }
        }
      }
      rt.clearActiveRunAnnotations(
        targetRid || undefined,
        stopTid && stopTid !== '__default__' ? stopTid : undefined,
      );
      rt.setAgentCursor(null);
      setActiveRun(targetRid, 'cancelled', stopTid);
      if (isFromComposer) {
        setText('');
      }
      if (targetRid) {
        const stopRes = await stopReceptionRunApi(originCanvasId, targetRid).catch(() => null);
        if (submissionSession === getSessionGeneration() && useCanvasStore.getState().activeCanvasId === originCanvasId) {
          recordStopReceipt(stopTid, targetRid, stopRes);
        }
      }
      return true;
    }

    const anchor =
      opts?.explicitAnchor !== undefined
        ? opts.explicitAnchor
        : isFromComposer
          ? pointAnchor
          : null;
    const canvasSnap = useCanvasStore.getState();
    const latestCharacterCards = mergeActiveCharacterCards(
      canvasSnap.folderCharacterCards,
      canvasSnap.canvasCharacterCards,
    );
    const referencedCharacterIds =
      opts?.explicitCharacterIds ??
      extractReferencedCharacterIds(
        clean,
        latestCharacterCards,
        isFromComposer ? mentionedCharacterIdsRef.current : new Map<string, string>(),
      );
    const fromComposerStyles =
      isFromComposer &&
      opts?.explicitStyleRefs === undefined &&
      opts?.explicitStyleCardIds === undefined;
    const submittedStyleRefs: SelectedStyleRef[] =
      opts?.explicitStyleRefs !== undefined
        ? opts.explicitStyleRefs
        : fromComposerStyles
          ? [...useRuntimeStore.getState().composerStyleRefs]
          : [];
    const submittedStyleCardIds: string[] =
      submittedStyleRefs.length > 0
        ? submittedStyleRefs.map((r) => r.style_id)
        : opts?.explicitStyleCardIds && opts.explicitStyleCardIds.length > 0
          ? opts.explicitStyleCardIds.slice(0, 3)
          : [];
    const submittedStyleTitles: string[] =
      submittedStyleRefs.length > 0
        ? submittedStyleRefs.map((r) => r.title)
        : opts?.explicitStyleTitles && opts.explicitStyleTitles.length > 0
          ? opts.explicitStyleTitles.slice(0, 3)
          : [];
    const rawAnnotations =
      opts?.explicitAnnotations && opts.explicitAnnotations.length > 0
        ? opts.explicitAnnotations
        : undefined;
    const explicitCommentIds =
      opts?.explicitCommentIds && opts.explicitCommentIds.length > 0
        ? opts.explicitCommentIds
        : undefined;
    const wireAttachments: MessageAttachmentItem[] = [];
    const consumedUploadNodeIds = new Set<string>();
    if (opts?.explicitAttachments && opts.explicitAttachments.length > 0) {
      for (const att of opts.explicitAttachments) {
        wireAttachments.push({ ...att });
        if (isFromComposer && att.node_id) {
          consumedUploadNodeIds.add(att.node_id);
        }
      }
    } else if (isFromComposer) {
      for (const nid of selIds) {
        const att = uploadedAttachmentsByNodeIdRef.current.get(nid);
        if (att) {
          wireAttachments.push({ ...att });
          consumedUploadNodeIds.add(nid);
        }
      }
    }
    if (isFromComposer) {
      for (const nid of selIds) {
        if (uploadedAttachmentsByNodeIdRef.current.has(nid)) {
          consumedUploadNodeIds.add(nid);
        }
      }
    }

    const curProvider = useRuntimeStore.getState().providerStatus;
    const curAgentModel = usePreferencesStore.getState().agentModel;
    const setupHint = agentSetupHint(curAgentModel, curProvider);
    if (!opts?.bypassByok && setupHint) {
      setPendingByokAction(() =>
        submitTaskToReceptionRef.current(clean, {
          bypassByok: true,
          fromComposer: isFromComposer,
          explicitNodeIds: selIds,
          explicitFocusedNodeIds: focusedIds,
          explicitAnchor: anchor,
          explicitCharacterIds: referencedCharacterIds,
          ...(submittedStyleRefs.length > 0
            ? { explicitStyleRefs: submittedStyleRefs }
            : {}),
          ...(submittedStyleCardIds.length > 0
            ? { explicitStyleCardIds: submittedStyleCardIds }
            : {}),
          ...(submittedStyleTitles.length > 0
            ? { explicitStyleTitles: submittedStyleTitles }
            : {}),
          explicitCommentIds,
          explicitAnnotations: rawAnnotations,
          explicitAttachments: wireAttachments.length > 0 ? wireAttachments : undefined,
          explicitThreadId: opts?.explicitThreadId,
        }).then(() => undefined),
      );
      showToast(setupHint, 'info');
      openSettingsModal(true, 'providers');
      return false;
    }

    const targetThreadId = opts?.explicitThreadId || validActiveThreadId || receptionThread?.id || '';
    const rtBeforeSend = useRuntimeStore.getState();
    const targetRunState = targetThreadId ? rtBeforeSend.activeRunsByThread[targetThreadId] : undefined;
    const targetHasLiveRun = Boolean(
      targetThreadId &&
        (useChatStreamStore.getState().streamingByThread[targetThreadId] ||
          (targetRunState?.status &&
            targetRunState.status !== 'completed' &&
            targetRunState.status !== 'failed' &&
            targetRunState.status !== 'cancelled' &&
            targetRunState.status !== 'stopped')),
    );

    const launchId = `launch_${Date.now()}_${Math.random().toString(36).slice(2, 8)}`;
    const launchKey = targetThreadId || '__default__';
    pendingLaunchByThreadRef.current.set(launchKey, launchId);
    useRuntimeStore.getState().clearPendingLaunchCancelled(launchKey);

    setDismissedLiveKeys((prev) => {
      if (!prev.pending && !prev.__live__ && (!targetThreadId || !prev[targetThreadId])) {
        return prev;
      }
      const next = { ...prev };
      delete next.pending;
      delete next.__live__;
      if (targetThreadId) delete next[targetThreadId];
      return next;
    });

    const tempMsgId = `msg_u_${Date.now()}`;
    const wasTargetWaitingApproval = Boolean(
      targetThreadId &&
        targetRunState?.status === 'waiting_approval' &&
        targetRunState.runId,
    );
    const approvalReplaceRunId = wasTargetWaitingApproval ? targetRunState!.runId : null;
    const prevApprovalNote = wasTargetWaitingApproval
      ? targetRunState?.approvalPlanNote
      : undefined;
    const prevBanner = wasTargetWaitingApproval ? rtBeforeSend.composerBanner : null;
    const prevStreamSnap =
      wasTargetWaitingApproval && targetThreadId
        ? useChatStreamStore.getState().streamingByThread[targetThreadId]
        : undefined;
    const optimisticRepId = `msg_rep_${tempMsgId}`.slice(0, 64);

    const syncRuntimeSnapshotSilently = () => {
      void fetchCanvasRuntimeSnapshot(originCanvasId)
        .then((snap) => {
          if (submissionSession === getSessionGeneration() && useCanvasStore.getState().activeCanvasId === originCanvasId) {
            useRuntimeStore
              .getState()
              .hydrateFromSnapshot(snap, undefined, { preserveTransientUi: true });
          }
        })
        .catch(() => {});
    };

    const rollbackOptimisticApprovalReplace = (tid: string) => {
      if (!wasTargetWaitingApproval || !tid) return;
      const rtCur = useRuntimeStore.getState();
      rtCur.removeThreadMessage(tid, optimisticRepId);
      if (
        approvalReplaceRunId &&
        !isRunTerminated(approvalReplaceRunId) &&
        rtCur.activeRunsByThread[tid]?.runId === approvalReplaceRunId
      ) {
        rtCur.setActiveRun(
          approvalReplaceRunId,
          'waiting_approval',
          tid,
          prevApprovalNote,
        );
        if (prevStreamSnap) {
          useChatStreamStore.setState((s) => ({
            streamingByThread: {
              ...s.streamingByThread,
              [tid]: prevStreamSnap,
            },
          }));
        } else {
          rtCur.clearThreadStreaming(tid, approvalReplaceRunId);
        }
        const curBannerNow = useRuntimeStore.getState().composerBanner;
        if (
          (curBannerNow === null || curBannerNow.kind === 'delivered') &&
          prevBanner?.kind === 'waiting_approval'
        ) {
          rtCur.setComposerBanner(prevBanner);
        }
      }
      syncRuntimeSnapshotSilently();
    };

    if (targetThreadId) {
      clearThreadSuggestions(targetThreadId);
      if (wasTargetWaitingApproval && approvalReplaceRunId) {
        useRuntimeStore.getState().upsertApprovalReplacedMessage(targetThreadId, {
          id: optimisticRepId,
          content: '已取消上一版待确认生成，按新指令重新调整',
          runId: approvalReplaceRunId,
          createdAt: new Date(Date.now() - 2).toISOString(),
          isOptimistic: true,
        });
      }
      appendThreadMessage(targetThreadId, {
        id: tempMsgId,
        role: 'user',
        content: clean,
        isOptimistic: true,
        selectedNodeIds: selIds,
        focusedNodeIds: focusedIds.length > 0 ? focusedIds : undefined,
        ...(wireAttachments.length > 0 ? { attachments: wireAttachments } : {}),
        pointAnchor: anchor ?? undefined,
        characterIds: referencedCharacterIds.length > 0 ? referencedCharacterIds : undefined,
        ...(submittedStyleRefs.length > 0 ? { styleRefs: submittedStyleRefs } : {}),
        ...(submittedStyleCardIds.length > 0 ? { styleCardIds: submittedStyleCardIds } : {}),
        ...(submittedStyleTitles.length > 0 ? { styleTitles: submittedStyleTitles } : {}),
        ...(explicitCommentIds ? { commentIds: explicitCommentIds } : {}),
        ...(rawAnnotations
          ? { rawAnnotations, annotationCount: rawAnnotations.length }
          : {}),
        createdAt: new Date().toISOString(),
      });
      if (wasTargetWaitingApproval && approvalReplaceRunId) {
        useRuntimeStore.getState().setActiveRun(approvalReplaceRunId, 'running', targetThreadId);
        startThreadStreaming(targetThreadId, approvalReplaceRunId, {
          resetForNewTurn: true,
        });
      } else if (!targetHasLiveRun) {
        startThreadStreaming(targetThreadId, 'pending');
      }
    }

    placeAgentCursorForSend({
      pointAnchor: anchor,
      nodeIds: selIds.length > 0 ? selIds : focusedIds,
      fallbackPos: getViewportCenter(),
    });

    rememberPrompt({
      canvasId: originCanvasId, threadId: targetThreadId, launchId,
      text: clean,
      selectedNodeIds: selIds,
      ...(focusedIds.length > 0 ? { focusedNodeIds: focusedIds } : {}),
      pointAnchor: anchor ?? undefined,
      characterIds: referencedCharacterIds.length > 0 ? referencedCharacterIds : undefined,
      ...(submittedStyleRefs.length > 0 ? { styleRefs: submittedStyleRefs } : {}),
      ...(submittedStyleCardIds.length > 0 ? { styleCardIds: submittedStyleCardIds } : {}),
      ...(submittedStyleTitles.length > 0 ? { styleTitles: submittedStyleTitles } : {}),
      ...(explicitCommentIds ? { commentIds: explicitCommentIds } : {}),
      ...(rawAnnotations ? { rawAnnotations } : {}),
      ...(wireAttachments.length > 0 ? { attachments: wireAttachments } : {}),
    });
    if (isFromComposer) {
      mentionLinkedNodesRef.current.clear();
      mentionedCharacterIdsRef.current.clear();
      clearComposerRefNodes();
      clearExcludedSelectedIds();
      if (
        submittedStyleRefs.length > 0 ||
        useRuntimeStore.getState().composerStyleRefs.length > 0
      ) {
        clearComposerStyleRefs();
      }
      resetPromptHistory();
      setText('');
      setAtMatch(null);
      setHashMatch(null);
      setPointAnchor(null);
      setExpanded(false);
    }
    setComposerBanner({
      kind: 'delivered',
      agentText: 'Agent 已收到你的指令，正在规划处理…',
    });

    setSubmittingSendCount((c) => c + 1);
    try {
      await flushPendingNodeMutations();
      if (submissionSession !== getSessionGeneration()) return false;
      const rtPreFlight = useRuntimeStore.getState();
      if (
        useCanvasStore.getState().activeCanvasId !== originCanvasId ||
        cancelledLaunchIdsRef.current.has(launchId) ||
        rtPreFlight.isPendingLaunchCancelled(launchKey, launchId)
      ) {
        if (useCanvasStore.getState().activeCanvasId === originCanvasId && targetThreadId) {
          useRuntimeStore.getState().removeThreadMessage(targetThreadId, tempMsgId);
          if (wasTargetWaitingApproval) {
            rollbackOptimisticApprovalReplace(targetThreadId);
          } else if (!targetHasLiveRun) {
            clearThreadStreaming(targetThreadId, 'pending');
          }
        }
        return false;
      }
      const effectiveGenMode = resolveEffectiveGenerationMode(
        useCanvasStore.getState().canvasSettings.generation_mode,
        useAuthStore.getState().user?.preferences?.generation_mode,
        usePreferencesStore.getState().generationMode,
      );
      const res = await triggerReceptionRun(originCanvasId, clean, {
        threadId: targetThreadId || undefined,
        selectedNodeIds: selIds,
        focusedNodeIds: focusedIds,
        generationMode: effectiveGenMode,
        ...(wireAttachments.length > 0
          ? { attachments: wireAttachments as unknown as Record<string, unknown>[] }
          : {}),
        pointAnchor: anchor,
        viewportRect: resolveViewportFlowRect(),
        ...(referencedCharacterIds.length > 0 ? { characterIds: referencedCharacterIds } : {}),
        ...(submittedStyleCardIds.length > 0 ? { styleCardIds: submittedStyleCardIds } : {}),
        ...(explicitCommentIds ? { commentIds: explicitCommentIds } : {}),
        ...(rawAnnotations ? { annotations: rawAnnotations } : {}),
      });
      if (submissionSession !== getSessionGeneration()) return false;
      const resolvedTid = res.thread_id || targetThreadId;
      const rtNow = useRuntimeStore.getState();
      rtNow.bindPromptRun(launchId, res);
      const launchCancelled =
        cancelledLaunchIdsRef.current.has(launchId) ||
        rtNow.isPendingLaunchCancelled(launchKey, launchId) ||
        Boolean(
          resolvedTid &&
            resolvedTid !== launchKey &&
            rtNow.isPendingLaunchCancelled(resolvedTid, launchId),
        );
      const canvasChanged = useCanvasStore.getState().activeCanvasId !== originCanvasId;
      if (launchCancelled) {
        if (res.run_id) {
          markRunTerminated(res.run_id);
          void stopReceptionRunApi(originCanvasId, res.run_id).catch(() => {});
        }
        if (!canvasChanged && res.message_id && resolvedTid) {
          reconcileUserMessageId(resolvedTid, tempMsgId, res.message_id);
        }
        return false;
      }
      if (canvasChanged) return false;
      dismissFloatingAgentCard();
      if (res.thread_title && res.thread_id) {
        updateThreadTitle(res.thread_id, res.thread_title);
      }
      if (res.message_id && resolvedTid) {
        reconcileUserMessageId(resolvedTid, tempMsgId, res.message_id);
      }
      if (res.status === 'queued') {
        if (wasTargetWaitingApproval) {
          const rtQueued = useRuntimeStore.getState();
          if (targetThreadId) {
            rtQueued.removeThreadMessage(targetThreadId, optimisticRepId);
          }
          if (resolvedTid) {
            rtQueued.removeThreadMessage(resolvedTid, optimisticRepId);
            if (res.message_id) {
              rtQueued.removeThreadMessage(
                resolvedTid,
                `msg_rep_${res.message_id}`.slice(0, 64),
              );
            }
          }
          syncRuntimeSnapshotSilently();
        } else if (!targetHasLiveRun) {
          if (targetThreadId) clearThreadStreaming(targetThreadId, 'pending');
          if (resolvedTid && resolvedTid !== targetThreadId) {
            clearThreadStreaming(resolvedTid, 'pending');
          }
        }
        showToast('已排队，将在下一步处理你的插话', 'info');
        setComposerBanner({
          kind: 'delivered',
          agentText: '已排队，将在下一步处理你的插话',
        });
      } else {
        if (resolvedTid && res.run_id) {
          startThreadStreaming(resolvedTid, res.run_id);
        }
        setActiveRun(res.run_id, res.status, resolvedTid || undefined);
      }
      for (const nid of consumedUploadNodeIds) {
        uploadedAttachmentsByNodeIdRef.current.delete(nid);
      }
      return true;
    } catch (err) {
      if (submissionSession !== getSessionGeneration() || useCanvasStore.getState().activeCanvasId !== originCanvasId) return false;
      const errMsg = err instanceof Error ? err.message : '发送失败，请重试';
      if (targetThreadId) {
        if (wasTargetWaitingApproval) {
          rollbackOptimisticApprovalReplace(targetThreadId);
        } else if (!targetHasLiveRun) {
          clearThreadStreaming(targetThreadId, 'pending');
        }
      }
      setComposerBanner({
        kind: 'error', retry: { launchId },
        text: errMsg,
      });
      if (targetThreadId) {
        appendThreadMessage(targetThreadId, {
          id: `msg_u_err_${Date.now()}`,
          role: 'assistant',
          isError: true, launchId,
          content: errMsg,
          createdAt: new Date().toISOString(),
        });
      }
      return false;
    } finally {
      setSubmittingSendCount((c) => Math.max(0, c - 1));
      cancelledLaunchIdsRef.current.delete(launchId);
      if (pendingLaunchByThreadRef.current.get(launchKey) === launchId) {
        pendingLaunchByThreadRef.current.delete(launchKey);
      }
    }
  };
  submitTaskToReceptionRef.current = submitTaskToReception;

  const handleToggleDictation = (e: React.MouseEvent) => {
    e.stopPropagation();
    toggleDictation();
  };

  const uploadFilesAndBindRefs = useCallback(
    async (files: File[], attachToComposer = true) => {
      if (!useCanvasStore.getState().canEditActiveCanvas) {
        showToast('当前画布为只读浏览模式', 'warning');
        return;
      }
      if (files.length === 0) return;
      const validItems: { file: File; modality: NodeModality }[] = [];
      for (const file of files) {
        const check = validateMediaUploadFile(file);
        if (!check.ok) {
          setComposerBanner({ kind: 'error', text: check.error || '文件校验未通过' });
          continue;
        }
        validItems.push({ file, modality: check.modality });
      }
      if (validItems.length === 0) return;

      setUploadingCount((c) => c + validItems.length);
      const originCanvasId = useCanvasStore.getState().activeCanvasId;
      const createdIds: string[] = [];
      const baseCenter = getViewportCenter();

      for (let i = 0; i < validItems.length; i += 1) {
        const { file, modality } = validItems[i];
        try {
          if (originCanvasId && useCanvasStore.getState().activeCanvasId !== originCanvasId) {
            continue;
          }
          const uploaded = await uploadAssetApi(file, { ...resolveActiveCanvasUploadSpace(), nodeModality: modality });
          if (originCanvasId && useCanvasStore.getState().activeCanvasId !== originCanvasId) {
            continue;
          }
          const cleanName = file.name.replace(/\.[^.]+$/, '').slice(0, 28) || '上传素材';
          const rawSrvMedia = (uploaded.media_type || '').trim().toLowerCase();
          const resolvedModality: NodeModality =
            rawSrvMedia === 'image' ||
            rawSrvMedia === 'video' ||
            rawSrvMedia === 'audio' ||
            rawSrvMedia === 'text'
              ? rawSrvMedia
              : modality;
          const fallbackMime =
            resolvedModality === 'video'
              ? 'video/mp4'
              : resolvedModality === 'audio'
                ? 'audio/mpeg'
                : resolvedModality === 'text'
                  ? 'text/markdown'
                  : 'image/png';
          const resolvedMime = file.type || fallbackMime;
          const nid = addNode(resolvedModality, baseCenter, {
            title: cleanName,
            executionMode: 'manual',
            params: { is_uploaded: true, source: 'upload' },
            output: buildUploadedNodeOutput(uploaded, {
              file,
              mimeType: resolvedMime,
              prompt: `上传素材: ${file.name}`,
            }),
          });
          if (!nid) continue;
          setNodeRuntime(nid, { status: 'done', progress: 100 });
          uploadedAttachmentsByNodeIdRef.current.set(nid, {
            id: uploaded.id,
            name: file.name,
            url: uploaded.url,
            thumbnail_url: uploaded.thumbnail_url || uploaded.url,
            mime_type: resolvedMime,
            media_type: resolvedModality,
            node_id: nid,
          });
          createdIds.push(nid);
        } catch (err) {
          if (!originCanvasId || useCanvasStore.getState().activeCanvasId === originCanvasId) {
            setComposerBanner({
              kind: 'error',
              text: err instanceof Error ? err.message : '上传素材失败',
            });
          }
        } finally {
          setUploadingCount((c) => Math.max(0, c - 1));
        }
      }

      if (
        attachToComposer &&
        createdIds.length > 0 &&
        (!originCanvasId || useCanvasStore.getState().activeCanvasId === originCanvasId)
      ) {
        const latestRefs = useRuntimeStore.getState().composerRefNodeIds;
        setComposerRefNodes(Array.from(new Set([...latestRefs, ...createdIds])));
        setExpanded(true);
        requestAnimationFrame(() => inputRef.current?.focus());
      }
    },
    [
      addNode,
      getViewportCenter,
      setComposerBanner,
      setComposerRefNodes,
      setNodeRuntime,
      showToast,
    ],
  );

  const handlePasteMedia = useCallback(
    (e: React.ClipboardEvent) => {
      const items = Array.from(e.clipboardData?.items ?? []);
      const mediaFiles: File[] = [];
      for (const it of items) {
        if (
          it.kind === 'file' &&
          (it.type.startsWith('image/') ||
            it.type.startsWith('video/') ||
            it.type.startsWith('audio/'))
        ) {
          const f = it.getAsFile();
          if (f) mediaFiles.push(f);
        }
      }
      if (mediaFiles.length > 0) {
        e.preventDefault();
        void uploadFilesAndBindRefs(mediaFiles, true);
      }
    },
    [uploadFilesAndBindRefs],
  );

  const handleDropMedia = useCallback(
    (e: React.DragEvent) => {
      setDragOverComposer(false);
      const files = Array.from(e.dataTransfer?.files ?? []).filter(
        (f) =>
          f.type.startsWith('image/') ||
          f.type.startsWith('video/') ||
          f.type.startsWith('audio/'),
      );
      if (files.length > 0) {
        e.preventDefault();
        e.stopPropagation();
        void uploadFilesAndBindRefs(files, true);
      }
    },
    [uploadFilesAndBindRefs],
  );

  const handleStopRun = async () => {
    if (!useCanvasStore.getState().canEditActiveCanvas) {
      showToast('当前画布为只读浏览模式', 'warning');
      return;
    }
    const originCanvasId = useCanvasStore.getState().activeCanvasId || activeCanvasId;
    const targetTid = effectiveRunThreadId || validActiveThreadId || receptionThread?.id || undefined;
    const targetRid = effectiveRunId && effectiveRunId !== 'pending' ? effectiveRunId : null;
    const rt = useRuntimeStore.getState();
    const launchKey = targetTid || '__default__';
    const pendingLaunchId = pendingLaunchByThreadRef.current.get(launchKey);
    if (pendingLaunchId) {
      cancelledLaunchIdsRef.current.add(pendingLaunchId);
      rt.markPendingLaunchCancelled(launchKey, pendingLaunchId);
    } else {
      rt.markPendingLaunchCancelled(launchKey);
    }
    if (targetRid && liveDismissKey && liveDismissKey !== 'pending') {
      setDismissedLiveKeys((prev) => ({ ...prev, [liveDismissKey]: true }));
    }
    if (targetTid) {
      clearThreadStreaming(targetTid);
      rt.clearQueuedSteers(targetTid);
    } else {
      clearThreadStreaming();
      rt.clearQueuedSteers();
    }
    if (targetRid) {
      for (const [tid, st] of Object.entries(useChatStreamStore.getState().streamingByThread)) {
        if (st.runId === targetRid) {
          clearThreadStreaming(tid);
        }
      }
    }
    rt.clearActiveRunAnnotations(
      targetRid || undefined,
      targetTid && targetTid !== '__default__' ? targetTid : undefined,
    );
    rt.setAgentCursor(null);
    setActiveRun(targetRid, 'cancelled', targetTid);
    if (!originCanvasId || !targetRid || stoppingRun) return;
    setStoppingRun(true);
    try {
      const stopRes = await stopReceptionRunApi(originCanvasId, targetRid).catch(() => null);
      if (useCanvasStore.getState().activeCanvasId !== originCanvasId) return;
      recordStopReceipt(targetTid, targetRid, stopRes);
    } finally {
      setStoppingRun(false);
    }
  };

  const handleApproveWaitingRun = async (runId: string, opts?: SelectiveApproveOptions) => {
    if (!useCanvasStore.getState().canEditActiveCanvas) {
      showToast('当前画布为只读浏览模式', 'warning');
      return;
    }
    const originCanvasId = useCanvasStore.getState().activeCanvasId || activeCanvasId;
    if (!originCanvasId || !runId || approvingRunId === runId || rejectingRunId === runId) return;
    if (!opts?.approvedTaskIds?.length || !opts.reviewedTasks) return;
    const targetTid = resolveThreadIdForRun(runId, validActiveThreadId || receptionThread?.id);
    const isCurrent = captureApprovalGuard(originCanvasId, runId, targetTid, [...opts.approvedTaskIds, ...(opts.skippedTaskIds ?? [])]);
    setApprovingRunId(runId);
    try {
      await flushPendingNodeMutations();
      if (!isCurrent()) return;
      const res = await approveRunGenerationsApi(originCanvasId, runId, opts);
      if (!isCurrent()) return;
      const rt = useRuntimeStore.getState();
      setWaitingApprovalMinimized(false);
      for (const tk of rt.taskBoard) {
        if (tk.runId === runId && tk.awaitingApproval) {
          rt.updateTaskBoardItem(tk.id, { awaitingApproval: false });
        }
      }
      const nextStatus = res?.status === 'running' ? 'running' : 'waiting_generation';
      setDismissedLiveKeys((prev) => {
        if (!prev[runId]) return prev;
        const next = { ...prev };
        delete next[runId];
        return next;
      });
      setActiveRun(runId, nextStatus, targetTid);
      if (nextStatus === 'running' && targetTid) {
        startThreadStreaming(targetTid, runId);
      }
      setComposerBanner({
        kind: 'delivered',
        agentText:
          opts?.skippedTaskIds && opts.skippedTaskIds.length > 0
            ? `已批准 ${opts.approvedTaskIds?.length ?? 0} 项生成，跳过 ${opts.skippedTaskIds.length} 项`
            : '已确认，正在启动全部生成…',
      });
    } catch (err) {
      if (!isCurrent()) return;
      showToast(err instanceof Error ? err.message : '确认继续生成失败', 'warning');
    } finally {
      setApprovingRunId((cur) => (cur === runId ? null : cur));
    }
  };

  const handleRejectWaitingRun = async (runId: string, taskIds: string[]) => {
    if (!taskIds.length) return;
    if (!useCanvasStore.getState().canEditActiveCanvas) {
      showToast('当前画布为只读浏览模式', 'warning');
      return;
    }
    const originCanvasId = useCanvasStore.getState().activeCanvasId || activeCanvasId;
    if (!originCanvasId || !runId || rejectingRunId === runId || approvingRunId === runId) return;
    const targetTid = resolveThreadIdForRun(runId, validActiveThreadId || receptionThread?.id);
    const isCurrent = captureApprovalGuard(originCanvasId, runId, targetTid, taskIds);
    setRejectingRunId(runId);
    try {
      await flushPendingNodeMutations();
      if (!isCurrent()) return;
      await rejectRunGenerationsApi(originCanvasId, runId, taskIds);
      if (!isCurrent()) return;
      const rt = useRuntimeStore.getState();
      setWaitingApprovalMinimized(false);
      for (const tk of rt.taskBoard) {
        if (tk.runId === runId && tk.awaitingApproval) {
          rt.updateTaskBoardItem(tk.id, { awaitingApproval: false });
        }
      }
      setDismissedLiveKeys((prev) => {
        if (!prev[runId]) return prev;
        const next = { ...prev };
        delete next[runId];
        return next;
      });
      setActiveRun(runId, 'running', targetTid);
      if (targetTid) {
        startThreadStreaming(targetTid, runId);
      }
      setComposerBanner({
        kind: 'delivered',
        agentText: '已跳过本轮媒体生成，Agent 正在整理说明…',
      });
      showToast('已跳过本轮媒体生成，保留画布规划节点', 'info');
    } catch (err) {
      if (!isCurrent()) return;
      showToast(err instanceof Error ? err.message : '跳过生成失败', 'warning');
    } finally {
      setRejectingRunId((cur) => (cur === runId ? null : cur));
    }
  };

  const handleConfirmDeleteAction = async (
    runId: string,
    requestId: string,
    approve: boolean,
  ) => {
    if (!useCanvasStore.getState().canEditActiveCanvas) {
      showToast('当前画布为只读浏览模式', 'warning');
      return;
    }
    const originCanvasId = useCanvasStore.getState().activeCanvasId || activeCanvasId;
    const rtSnap = useRuntimeStore.getState();
    const conf = rtSnap.pendingConfirmations.find((c) => c.requestId === requestId);
    if (
      !originCanvasId ||
      !runId ||
      Object.keys(rtSnap.confirmingRequestIds).length > 0 ||
      conf?.status === 'executing'
    ) {
      return;
    }
    setConfirmingRequest(requestId, true);
    if (conf?.lastError) {
      setPendingConfirmationError(requestId, undefined);
    }
    try {
      const res = await confirmAgentActionApi(originCanvasId, runId, requestId, approve);
      if (useCanvasStore.getState().activeCanvasId !== originCanvasId) return;
      const resolvedKind = res.kind ?? conf?.kind;
      resolvePendingConfirmation(requestId, res.approved, {
        cancelled: Boolean(res.cancelled),
        resultPreview: res.result_preview,
        mediaUrls: res.media_urls,
      });
      const summary = parseChangesetSummary(res.changeset_summary);
      if (summary && summary.total > 0 && resolvedKind !== 'mcp_tool_call') {
        useRuntimeStore.getState().patchRunChangesetSummary(runId, summary);
      }
      const deletedCount =
        res.deleted_count ?? res.deleted_ids?.length ?? res.deleted_node_ids?.length ?? 0;
      showToast(
        formatConfirmResolvedToast(resolvedKind, deletedCount, res.approved),
        res.approved ? 'success' : 'info',
      );
    } catch (err) {
      if (useCanvasStore.getState().activeCanvasId !== originCanvasId) return;
      const status = (err as { status?: number } | null)?.status;
      const errMsg = err instanceof Error ? err.message : '处理确认失败';
      if (isStaleConfirmationError(status, errMsg)) {
        resolvePendingConfirmation(requestId, false, { cancelled: true });
        void fetchCanvasRuntimeSnapshot(originCanvasId)
          .then((snap) => {
            if (useCanvasStore.getState().activeCanvasId === originCanvasId) {
              useRuntimeStore
                .getState()
                .hydrateFromSnapshot(snap, undefined, { preserveTransientUi: true });
            }
          })
          .catch(() => {});
      } else if (conf?.kind === 'mcp_tool_call' && !/正在执行中/.test(errMsg)) {
        setPendingConfirmationError(requestId, errMsg);
      }
      showToast(errMsg, 'warning');
    } finally {
      setConfirmingRequest(requestId, false);
    }
  };

  const handleRevertFloatingRun = async (runId: string) => {
    if (!useCanvasStore.getState().canEditActiveCanvas) {
      showToast('当前画布为只读浏览模式', 'warning');
      return;
    }
    const originCanvasId = useCanvasStore.getState().activeCanvasId || activeCanvasId;
    if (!originCanvasId || !runId || revertingRunId) return;
    if (hasActualLiveRun) {
      showToast('任务正在运行中，请先停止后再撤销', 'warning');
      return;
    }
    setRevertingRunId(runId);
    try {
      const res = await revertReceptionRunApi(originCanvasId, runId);
      if (useCanvasStore.getState().activeCanvasId !== originCanvasId) return;
      const skippedList = res.skipped ?? [];
      const skippedSummary =
        skippedList.length > 0
          ? skippedList.map((s) => `${s.title || s.node_id}: ${s.reason}`).join('、')
          : '';
      if (res.reverted === 0) {
        showToast(
          skippedSummary
            ? `未能撤销任何变更（跳过 ${skippedList.length} 项：${skippedSummary}）`
            : '没有可撤销的变更',
          'warning',
        );
        return;
      }
      markRunMessagesReverted(runId);
      showToast(
        skippedSummary
          ? `已撤销 ${res.reverted} 项变更；跳过 ${skippedList.length} 项（${skippedSummary}）`
          : `已撤销 ${res.reverted} 项变更`,
        skippedList.length > 0 ? 'warning' : 'success',
      );
    } catch (err) {
      if (useCanvasStore.getState().activeCanvasId !== originCanvasId) return;
      showToast(err instanceof Error ? err.message : '撤销失败', 'warning');
    } finally {
      setRevertingRunId(null);
    }
  };

  const handleClientAction = async (act: AgentClientAction, key: string) => {
    if (act.action === 'open_settings') {
      if (!useCanvasStore.getState().canEditActiveCanvas) {
        showToast('当前画布为只读浏览模式', 'warning');
        return;
      }
      const sec = act.label.includes('预算') ? 'preferences' : 'providers';
      openSettingsModal(true, sec);
      return;
    }
    if (act.action === 'open_preview') {
      const targetId = act.nodeIds?.[0];
      if (targetId) {
        onFocusNode(targetId);
        const nd = nodesById.get(targetId);
        if (nd && nd.type === 'mediaNode') {
          openFullscreenNode(targetId);
        }
      }
      return;
    }
    if (act.action === 'download_zip') {
      if (downloadingActionKey) return;
      setDownloadingActionKey(key);
      try {
        const ids = act.nodeIds ?? [];
        await downloadBatchZipApi({ node_ids: ids, node_receipts: downloadReceipts(act, ids) });
        markGeneration('download', act.runId);
        showToast('已开始打包下载素材', 'success');
      } catch (err) {
        showToast(err instanceof Error ? err.message : '打包下载失败', 'warning');
      } finally {
        setDownloadingActionKey(null);
      }
    }
  };

  const hasRefs =
    refItems.length > 0 || composerStyleRefs.length > 0 || Boolean(pointAnchor);
  const canSend =
    !isSubmittingSend &&
    uploadingCount === 0 &&
    (composerDraft.trim().length > 0 || refItems.length > 0);
  const floatingHasInteractivePrompt = Boolean(
    floatingAgentCard?.clientActions?.some(
      (a) => a.action === 'ask_specs' || a.action === 'compare_candidates',
    ),
  );

  const activeModelOpt =
    agentModels.find((m) => m.id === agentModel) ?? agentModels[0];
  const activeThinkingOpt =
    thinkingLevels.find((o) => o.id === agentThinkingEffort) ?? thinkingLevels[0];
  const activeMediaTierOpt =
    qualityTiers.find((o) => o.id === mediaQualityTier) ??
    qualityTiers[0];

  const handleSelectMediaTier = useCallback(
    (tier: MediaQualityTier) => {
      setMediaQualityTier(tier);
      setMediaTierPopoverOpen(false);
      const curToken = useAuthStore.getState().token;
      if (curToken) {
        updateUserPreferencesApi({ media_tier: tier })
          .then((updated) => {
            if (useAuthStore.getState().token === curToken) {
              useAuthStore.getState().setSession(curToken, updated);
            }
          })
          .catch(() => {});
      }
    },
    [setMediaQualityTier],
  );

  return (
    <>
      <input
        ref={fileUploadInputRef}
        type="file"
        multiple
        accept="image/*,video/*,audio/*"
        className="hidden"
        onChange={(e) => {
          const picked = Array.from(e.target.files ?? []);
          if (picked.length > 0) {
            void uploadFilesAndBindRefs(picked, true);
          }
          e.target.value = '';
        }}
      />

      {/* 1. Floating Agent Cards & Progress Stack (when Right Agent Panel is closed) */}
      {canvasToolMode !== 'annotate' && (
        <div
          data-bottom-composer-stack="true"
          className="flex min-h-0 w-[min(580px,calc(var(--lumen-stage-w,100vw)-88px))] flex-col items-center gap-2"
        >
          <FloatingDeleteConfirmationCards
            confirmations={pendingDeleteConfirms}
            confirmingRequestId={confirmingRequestId}
            confirmingRequestIds={confirmingRequestIds}
            readOnly={!canEditActiveCanvas}
            folderCanEdit={activeFolderCanEdit}
            onInspectLibrary={(tab) => {
              if (tab === 'characters') {
                openCharacterModal(true);
              } else {
                openLibraryDrawer(true, tab);
              }
            }}
            onFocusNode={onFocusNode}
            onConfirmDelete={(runId, requestId, approve) =>
              void handleConfirmDeleteAction(runId, requestId, approve)
            }
          />

          {approvalRunId && (
            <FloatingWaitingApprovalCard
              approvalRunId={approvalRunId}
              approvalTitles={approvalTitles}
              minimized={waitingApprovalMinimized}
              setMinimized={setWaitingApprovalMinimized}
              approvingRunId={approvingRunId}
              rejectingRunId={rejectingRunId}
              readOnly={!canEditActiveCanvas}
              onOpenDrawer={() => {
                const targetTid = resolveThreadIdForRun(
                  approvalRunId,
                  validActiveThreadId || receptionThread?.id,
                );
                if (targetTid) setActiveThreadId(targetTid);
                setReceptionOpen(true);
              }}
              onApprove={(rid, opts) => void handleApproveWaitingRun(rid, opts)}
              onReject={(rid, ids) => void handleRejectWaitingRun(rid, ids)}
            />
          )}

          {showFloatingProgressPill && !approvalRunId && (
            <FloatingRunProgressPill
              stepCount={activeStream?.steps.length ?? 0}
              liveProgressText={liveProgressText}
              stoppingRun={stoppingRun}
              readOnly={!canEditActiveCanvas}
              onOpenDrawer={() => {
                if (effectiveRunThreadId) setActiveThreadId(effectiveRunThreadId);
                setReceptionOpen(true);
              }}
              onStopRun={() => void handleStopRun()}
              onDismiss={() => {
                if (!liveDismissKey) return;
                setDismissedLiveKeys((prev) => ({ ...prev, [liveDismissKey]: true }));
              }}
            />
          )}

          {(!hasActualLiveRun ||
            effectiveRunStatus === 'waiting_generation' ||
            floatingHasInteractivePrompt) &&
            !approvalRunId &&
            floatingAgentCard && (
              <FloatingAgentReplyCard
                card={floatingAgentCard}
                revertingRunId={revertingRunId}
                downloadingActionKey={downloadingActionKey}
                nodesById={nodesById}
                nodesByTitle={nodesByTitle}
                isRunBusy={floatingHasInteractivePrompt ? false : hasActualLiveRun}
                readOnly={!canEditActiveCanvas}
                onFocusNode={onFocusNode}
                onPreviewNode={(nodeId) => {
                  onFocusNode(nodeId);
                  const nd = nodesById.get(nodeId);
                  if (nd && nd.type === 'mediaNode') {
                    openFullscreenNode(nodeId);
                  }
                }}
                onSendPrompt={async (promptText, explicitNodeIds, sendOpts) => {
                  if (!useCanvasStore.getState().canEditActiveCanvas) {
                    showToast('当前画布为只读浏览模式', 'warning');
                    return false;
                  }
                  const ok = await submitTaskToReception(promptText, {
                    fromComposer: false,
                    ...(explicitNodeIds !== undefined ? { explicitNodeIds } : {}),
                    ...(sendOpts?.focusedNodeIds !== undefined
                      ? { explicitFocusedNodeIds: sendOpts.focusedNodeIds }
                      : {}),
                    ...(sendOpts?.pointAnchor !== undefined
                      ? { explicitAnchor: sendOpts.pointAnchor }
                      : {}),
                    ...(sendOpts?.characterIds !== undefined
                      ? { explicitCharacterIds: sendOpts.characterIds }
                      : {}),
                    ...(sendOpts?.styleRefs !== undefined
                      ? { explicitStyleRefs: sendOpts.styleRefs }
                      : {}),
                    ...(sendOpts?.styleCardIds !== undefined
                      ? { explicitStyleCardIds: sendOpts.styleCardIds }
                      : {}),
                    ...(sendOpts?.styleTitles !== undefined
                      ? { explicitStyleTitles: sendOpts.styleTitles }
                      : {}),
                    ...(sendOpts?.commentIds !== undefined
                      ? { explicitCommentIds: sendOpts.commentIds }
                      : {}),
                    ...(sendOpts?.rawAnnotations !== undefined
                      ? { explicitAnnotations: sendOpts.rawAnnotations }
                      : {}),
                    ...(sendOpts?.attachments !== undefined
                      ? { explicitAttachments: sendOpts.attachments }
                      : {}),
                    ...(floatingAgentCard.threadId
                      ? { explicitThreadId: floatingAgentCard.threadId }
                      : {}),
                  });
                  if (ok) {
                    setFloatingAgentCard((prev) =>
                      prev ? { ...prev, suggestions: undefined } : null,
                    );
                  }
                  return ok;
                }}
                onRevertRun={(rid) => void handleRevertFloatingRun(rid)}
                onOpenDrawer={() => {
                  if (floatingAgentCard.threadId) {
                    setActiveThreadId(floatingAgentCard.threadId);
                  }
                  setReceptionOpen(true);
                }}
                onDismiss={dismissFloatingAgentCard}
                onClientAction={(act, key) => void handleClientAction(act, key)}
                onSelectSuggestion={(sug) => {
                  if (!useCanvasStore.getState().canEditActiveCanvas) {
                    showToast('当前画布为只读浏览模式', 'warning');
                    return;
                  }
                  setFloatingAgentCard((prev) =>
                    prev ? { ...prev, suggestions: undefined } : null,
                  );
                  void submitTaskToReception(sug, {
                    fromComposer: false,
                    ...(floatingAgentCard.threadId
                      ? { explicitThreadId: floatingAgentCard.threadId }
                      : {}),
                  });
                }}
              />
            )}
        </div>
      )}

      {/* 2a. Memory Saved / Undo Banner */}
      {memorySavedBanner && (
        <div className="lumen-anim-pill-float pointer-events-auto flex max-w-[min(600px,calc(var(--lumen-stage-w,100vw)-88px))] shrink-0 items-center gap-2.5 rounded-[10px] border border-accent/30 bg-elevated/95 px-3 py-1.5 text-[12px] text-fg shadow-lm-md backdrop-blur-md">
          <Brain className="h-3.5 w-3.5 shrink-0 text-accent" />
          <span className="max-w-[340px] truncate">
            <strong className="font-medium text-fg">
              {getMemoryScopeBannerLabel(memorySavedBanner.scope)}：
            </strong>
            <span className="text-fg-muted">{memorySavedBanner.memory.text}</span>
          </span>
          {(memorySavedBanner.scope === 'user' ||
            (canEditActiveCanvas &&
              (memorySavedBanner.scope !== 'project' || activeFolderCanEdit))) && (
            <button
              type="button"
              onClick={() => void undoSavedMemory(memorySavedBanner)}
              className="shrink-0 font-medium text-accent hover:underline cursor-pointer"
            >
              撤销
            </button>
          )}
          <IconButton
            size="xs"
            title="关闭"
            aria-label="关闭记忆提示"
            onClick={() => setMemorySavedBanner(null)}
          >
            <X className="h-3 w-3" />
          </IconButton>
        </div>
      )}

      {/* 2b. Standalone Error / Completion / Delivered Banner */}
      <StandaloneComposerBanner
        receptionOpen={false}
        onFocusNode={onFocusNode}
        onRetryPrompt={onRetryPrompt}
      />

      {/* 3. Sleek Lumen Bottom Command Bar (when Right Agent Panel is closed) */}
      {canvasToolMode !== 'annotate' &&
        (!canEditActiveCanvas ? (
          <div className="lumen-anim-pill-float pointer-events-auto flex max-w-[min(660px,calc(var(--lumen-stage-w,100vw)-88px))] shrink-0 flex-wrap items-center justify-center gap-2.5 rounded-[12px] border border-warn/30 bg-elevated/95 px-3.5 py-2 text-[12px] text-fg-muted shadow-lm-md backdrop-blur-md">
            <Lock className="h-3.5 w-3.5 shrink-0 text-warn" />
            <span className="font-medium text-fg">只读浏览模式</span>
            <Button
              size="sm"
              variant="secondary"
              onClick={() => setReceptionOpen(true)}
            >
              打开面板
            </Button>
            {activeCanvasPendingRequestId ? (
              <Badge tone="warn">等待作者审批中…</Badge>
            ) : (
              <Button
                size="sm"
                variant="primary"
                onClick={() => {
                  if (!activeCanvasId) return;
                  openRequestEditModal({
                    resourceType: 'canvas',
                    resourceId: activeCanvasId,
                    resourceTitle: activeCanvasTitle,
                    folderId: activeFolderId,
                    folderName: activeFolderName,
                    ownerName: activeCanvasOwnerName,
                  });
                }}
              >
                申请编辑权限
              </Button>
            )}
          </div>
        ) : (
          <div className="pointer-events-auto flex shrink-0 items-end justify-center">
            {!expanded ? (
              <div
                onClick={() => {
                  setExpanded(true);
                  requestAnimationFrame(() => inputRef.current?.focus());
                }}
                onDragOver={(e) => {
                  e.preventDefault();
                  setDragOverComposer(true);
                }}
                onDragLeave={() => setDragOverComposer(false)}
                onDrop={handleDropMedia}
                className={`flex h-11.5 w-[min(680px,calc(var(--lumen-stage-w,100vw)-88px))] items-center gap-2.5 rounded-full border bg-elevated/90 px-4 shadow-lm-md backdrop-blur-xl transition-[border-color,box-shadow] cursor-text ${
                  dragOverComposer
                    ? 'border-accent ring-3 ring-accent-ring'
                    : 'border-line-strong/80 hover:border-fg-faint/45'
                }`}
              >
                {hasRefs ? (
                  <div className="flex shrink-0 items-center gap-1.5">
                    {refItems.slice(0, 3).map((item) => (
                      <RefThumbCard
                        key={item.id}
                        item={item}
                        sizeClass="h-7 w-7"
                        onRemove={handleRemoveRef}
                      />
                    ))}
                    {refItems.length > 3 && (
                      <Badge tone="neutral">+{refItems.length - 3}</Badge>
                    )}
                    {composerStyleRefs.slice(0, 1).map((sref) => (
                      <span
                        key={sref.style_id}
                        onClick={(e) => e.stopPropagation()}
                        title={`本轮${sref.kind === 'format' ? '媒介规范' : '风格'}参考：${sref.title}`}
                        className={`inline-flex h-6 items-center gap-1 rounded-full border border-accent/35 bg-accent-soft pr-1 pl-2 text-[11px] font-medium text-accent ${
                          isSubmittingSend ? 'opacity-65' : ''
                        }`}
                      >
                        <Palette className="h-3 w-3 shrink-0" />
                        <span className="max-w-[92px] truncate">{sref.title}</span>
                        <button
                          type="button"
                          disabled={isSubmittingSend}
                          title="移除该风格参考"
                          aria-label={`移除风格参考 ${sref.title}`}
                          onClick={(e) => {
                            e.stopPropagation();
                            removeComposerStyleRef(sref.style_id);
                          }}
                          className="inline-flex h-3.5 w-3.5 items-center justify-center rounded-full text-accent/80 hover:bg-accent/15 hover:text-accent disabled:pointer-events-none disabled:opacity-45 cursor-pointer"
                        >
                          <X className="h-2.5 w-2.5" />
                        </button>
                      </span>
                    ))}
                    {composerStyleRefs.length > 1 && (
                      <span
                        onClick={(e) => e.stopPropagation()}
                        title={composerStyleRefs
                          .slice(1)
                          .map((s) => s.title)
                          .join('、')}
                        className="inline-flex shrink-0"
                      >
                        <Badge tone="accent">+{composerStyleRefs.length - 1}</Badge>
                      </span>
                    )}
                    {pointAnchor && (
                      <Badge tone="accent" className="gap-1">
                        <MapPin className="h-3 w-3" />
                        <span>定位点</span>
                      </Badge>
                    )}
                  </div>
                ) : (
                  <Sparkles className="h-4 w-4 shrink-0 text-accent" />
                )}

                {ambientSelectedIds.length > 0 && (
                  <div
                    onClick={(e) => e.stopPropagation()}
                    className="inline-flex h-6 shrink-0 items-center gap-1 rounded-full border border-line bg-control/85 px-2 text-[11px] text-fg-muted"
                  >
                    <button
                      type="button"
                      title="定位到当前画布已选节点（可直接用「这个画面」指代）"
                      onClick={(e) => {
                        e.stopPropagation();
                        onFocusNode(ambientSelectedIds[0]);
                      }}
                      className="inline-flex items-center gap-1 hover:text-fg cursor-pointer"
                    >
                      <span className="h-1.5 w-1.5 shrink-0 rounded-full bg-accent" />
                      <span className="max-w-[160px] truncate">
                        {ambientSummaryLabel}
                      </span>
                    </button>
                    <button
                      type="button"
                      title="显式引用到本条消息"
                      onClick={handlePromoteAmbientToRefs}
                      className="shrink-0 rounded-[4px] px-1 font-medium text-accent transition-colors hover:bg-accent-soft cursor-pointer"
                    >
                      + 引用
                    </button>
                    <button
                      type="button"
                      title="忽略当前画布选中项"
                      aria-label="忽略当前画布选中项"
                      onClick={handleDismissAmbientSelection}
                      className="inline-flex h-3.5 w-3.5 shrink-0 items-center justify-center rounded-full text-fg-faint transition-colors hover:bg-hover hover:text-fg cursor-pointer"
                    >
                      <X className="h-2.5 w-2.5" strokeWidth={2} />
                    </button>
                  </div>
                )}

                <span
                  className={`min-w-0 flex-1 truncate text-[13px] select-none ${
                    composerDraft.trim() ? 'text-fg' : 'text-fg-faint'
                  }`}
                >
                  {uploadingCount > 0
                    ? `正在上传 ${uploadingCount} 个素材…`
                    : composerDraft.trim() ||
                      (Boolean(approvalRunId) || effectiveRunStatus === 'waiting_approval'
                        ? '待确认生成中，直接发消息可取消上版并按新指令调整…'
                        : '继续描述，输入 / 调用技能，@ 引用节点，# 挂载风格')}
                </span>

                <div
                  onClick={(e) => e.stopPropagation()}
                  className="flex shrink-0 items-center gap-1"
                >
                  <Tooltip label="上传参考素材">
                    <IconButton
                      size="sm"
                      aria-label="上传参考素材"
                      onClick={() => fileUploadInputRef.current?.click()}
                    >
                      <Paperclip className="h-3.5 w-3.5" />
                    </IconButton>
                  </Tooltip>

                  <Tooltip label="框选批注" shortcut="A">
                    <IconButton
                      size="sm"
                      aria-label="框选批注"
                      onClick={handleStartCircleToAgent}
                    >
                      <PenTool className="h-3.5 w-3.5" />
                    </IconButton>
                  </Tooltip>

                  <span className="mx-0.5 h-4 w-px bg-line" />

                  <Tooltip label="展开 Agent 面板" shortcut={shortcut('Ctrl+J')}>
                    <button
                      type="button"
                      onClick={() => setReceptionOpen(true)}
                      className="inline-flex h-7 items-center gap-1.5 rounded-full px-2.5 text-[12px] font-medium text-fg-muted hover:bg-hover hover:text-fg cursor-pointer"
                    >
                      <PanelRightOpen className="h-3.5 w-3.5" />
                      <span className="hidden sm:inline">展开面板</span>
                      <Kbd>{shortcut('Ctrl+J')}</Kbd>
                    </button>
                  </Tooltip>
                </div>
              </div>
            ) : (
              <div
                onClick={() => inputRef.current?.focus()}
                onDragOver={(e) => {
                  e.preventDefault();
                  setDragOverComposer(true);
                }}
                onDragLeave={() => setDragOverComposer(false)}
                onDrop={handleDropMedia}
                className={`relative flex w-[min(680px,calc(var(--lumen-stage-w,100vw)-88px))] flex-col gap-2 rounded-[22px] border bg-elevated/92 px-4 pt-3.5 pb-3 shadow-lm-lg backdrop-blur-2xl transition-[border-color,box-shadow] cursor-text ${
                  dragOverComposer
                    ? 'border-accent ring-3 ring-accent-ring'
                    : 'border-line-strong/80 focus-within:border-accent/55 focus-within:ring-3 focus-within:ring-accent-ring'
                }`}
              >
                {atMatch && mentionCandidates.length > 0 ? (
                  <AtMentionMenu
                    candidates={mentionCandidates}
                    query={atMatch.query}
                    activeIndex={atActiveIdx}
                    onSelect={handleSelectMentionNode}
                    onHoverIndex={setAtActiveIdx}
                    onDismiss={() => setAtMatch(null)}
                    className="absolute bottom-full left-2 mb-2 max-w-[calc(100%-16px)]"
                  />
                ) : hashMatch ? (
                  <StyleMentionMenu
                    ref={styleMenuRef}
                    open
                    query={hashMatch.query}
                    selectedStyleIds={composerStyleRefs.map((r) => r.style_id)}
                    onSelect={handleSelectHashStyle}
                    onDismiss={() => setHashMatch(null)}
                    className="absolute bottom-full left-2 mb-2 max-w-[calc(100%-16px)]"
                  />
                ) : slashCandidates.length > 0 ? (
                  <SlashCommandMenu
                    commands={slashCandidates}
                    activeIndex={slashActiveIdx}
                    onSelect={handleSelectSlashCommand}
                    onHoverIndex={setSlashActiveIdx}
                    onDismiss={() => setSlashDismissedForDraft(composerDraft)}
                    className="absolute bottom-full left-2 mb-2 max-w-[calc(100%-16px)]"
                  />
                ) : null}

                <Suspense fallback={null}>
                  <ComposerScope text={composerDraft} nodes={allMentionableNodes} refs={refItems.map(r => r.id)}
                    ambient={ambientSelectedIds} cards={mergedCharacterCards}
                    characterIds={extractReferencedCharacterIds(composerDraft, mergedCharacterCards, mentionedCharacterIdsRef.current)} />
                </Suspense>
                {ambientSelectedIds.length > 0 && (
                  <div
                    onClick={(e) => e.stopPropagation()}
                    className="pointer-events-none absolute -top-2.5 right-9 left-4 z-10 flex items-center"
                  >
                    <div className="pointer-events-auto inline-flex h-5 max-w-full items-center gap-1 rounded-full border border-line-strong bg-elevated px-2 text-[11px] text-fg-muted shadow-2xs">
                      <button
                        type="button"
                        title="定位到当前画布已选节点（可直接用「这个画面」指代）"
                        onClick={(e) => {
                          e.stopPropagation();
                          onFocusNode(ambientSelectedIds[0]);
                        }}
                        className="inline-flex min-w-0 items-center gap-1 hover:text-fg cursor-pointer"
                      >
                        <span className="h-1.5 w-1.5 shrink-0 rounded-full bg-accent" />
                        <span className="max-w-[220px] truncate">
                          {ambientSummaryLabel}
                        </span>
                      </button>
                      <button
                        type="button"
                        title="显式引用到本条消息"
                        onClick={handlePromoteAmbientToRefs}
                        className="shrink-0 rounded-[4px] px-1 font-medium text-accent transition-colors hover:bg-accent-soft cursor-pointer"
                      >
                        + 引用
                      </button>
                      <button
                        type="button"
                        title="忽略当前画布选中项"
                        aria-label="忽略当前画布选中项"
                        onClick={handleDismissAmbientSelection}
                        className="inline-flex h-3.5 w-3.5 shrink-0 items-center justify-center rounded-full text-fg-faint transition-colors hover:bg-hover hover:text-fg cursor-pointer"
                      >
                        <X className="h-2.5 w-2.5" strokeWidth={2} />
                      </button>
                    </div>
                  </div>
                )}

                {hasComposerClearable && (
                  <div
                    onClick={(e) => e.stopPropagation()}
                    className="absolute top-2.5 right-2.5 z-10"
                  >
                    <Tooltip label="清空输入">
                      <button
                        type="button"
                        disabled={isSubmittingSend}
                        onClick={handleClearComposer}
                        aria-label="清空输入"
                        className="flex h-6 w-6 items-center justify-center rounded-full text-fg-faint transition-colors hover:bg-control hover:text-fg disabled:pointer-events-none disabled:opacity-45 cursor-pointer"
                      >
                        <X className="h-3.5 w-3.5" strokeWidth={2} />
                      </button>
                    </Tooltip>
                  </div>
                )}

                {(hasRefs || uploadingCount > 0) && (
                  <div
                    className={`flex flex-wrap items-center gap-2 ${
                      hasComposerClearable ? 'pr-7' : ''
                    }`}
                  >
                    {composerStyleRefs.map((sref) => (
                      <span
                        key={sref.style_id}
                        onClick={(e) => e.stopPropagation()}
                        title={`本轮${sref.kind === 'format' ? '媒介规范' : '风格'}参考：${sref.title}${sref.default_ratio ? ` (${sref.default_ratio})` : ''}`}
                        className={`inline-flex h-7 items-center gap-1.5 rounded-[7px] border border-accent/35 bg-accent-soft pr-1.5 pl-2 text-[12px] font-medium text-accent ${
                          isSubmittingSend ? 'opacity-65' : ''
                        }`}
                      >
                        <Palette className="h-3 w-3 shrink-0" />
                        <span className="max-w-[144px] truncate">{sref.title}</span>
                        <button
                          type="button"
                          disabled={isSubmittingSend}
                          title="移除该风格参考"
                          aria-label={`移除风格参考 ${sref.title}`}
                          onClick={(e) => {
                            e.stopPropagation();
                            removeComposerStyleRef(sref.style_id);
                          }}
                          className="inline-flex h-4 w-4 items-center justify-center rounded-[4px] text-accent/80 transition-colors hover:bg-accent/15 hover:text-accent disabled:pointer-events-none disabled:opacity-45 cursor-pointer"
                        >
                          <X className="h-3 w-3" />
                        </button>
                      </span>
                    ))}
                    {refItems.map((item) => (
                      <RefThumbCard
                        key={item.id}
                        item={item}
                        sizeClass="h-9 w-9"
                        onRemove={handleRemoveRef}
                      />
                    ))}
                    {uploadingCount > 0 && (
                      <span className="inline-flex h-9 items-center gap-1.5 rounded-[8px] border border-line bg-control px-2.5 text-[12px] text-fg-muted">
                        <Loader2 className="h-3.5 w-3.5 animate-spin text-accent" />
                        <span>上传中 ({uploadingCount})</span>
                      </span>
                    )}
                    {pointAnchor && (
                      <span
                        onClick={(e) => e.stopPropagation()}
                        className="inline-flex h-7 items-center gap-1 rounded-[7px] border border-accent/30 bg-accent-soft px-2 text-[12px] text-accent"
                      >
                        <MapPin className="h-3 w-3" />
                        <span>定位点</span>
                        <button
                          type="button"
                          onClick={() => setPointAnchor(null)}
                          className="ml-0.5 opacity-75 hover:opacity-100 cursor-pointer"
                        >
                          <X className="h-3 w-3" />
                        </button>
                      </span>
                    )}
                  </div>
                )}

                <textarea
                  ref={inputRef}
                  value={composerDraft}
                  onPaste={handlePasteMedia}
                  onChange={(e) => {
                    const v = e.target.value;
                    resetPromptHistory();
                    setText(v);
                    setSlashDismissedForDraft(null);
                    setSlashActiveIdx(0);
                    const m = detectAtMentionAtCursor(v, e.target.selectionStart, {
                      nodes: allMentionableNodes,
                      characterCards: mergedCharacterCards,
                    });
                    setAtMatch(m);
                    setAtActiveIdx(0);
                    setHashMatch(m ? null : detectHashStyleAtCursor(v, e.target.selectionStart));
                  }}
                  onKeyUp={(e) => {
                    if (
                      e.key === 'ArrowLeft' ||
                      e.key === 'ArrowRight' ||
                      e.key === 'Home' ||
                      e.key === 'End'
                    ) {
                      const m = detectAtMentionAtCursor(
                        e.currentTarget.value,
                        e.currentTarget.selectionStart,
                        {
                          nodes: allMentionableNodes,
                          characterCards: mergedCharacterCards,
                        },
                      );
                      setAtMatch(m);
                      setHashMatch(
                        m
                          ? null
                          : detectHashStyleAtCursor(
                              e.currentTarget.value,
                              e.currentTarget.selectionStart,
                            ),
                      );
                    }
                  }}
                  onKeyDown={(e) => {
                    if (e.defaultPrevented || e.nativeEvent.isComposing || e.keyCode === 229) return;

                    if (atMatch && mentionCandidates.length > 0) {
                      if (e.key === 'ArrowDown') {
                        e.preventDefault();
                        e.stopPropagation();
                        setAtActiveIdx((i) => (i + 1) % mentionCandidates.length);
                        return;
                      }
                      if (e.key === 'ArrowUp') {
                        e.preventDefault();
                        e.stopPropagation();
                        setAtActiveIdx(
                          (i) => (i - 1 + mentionCandidates.length) % mentionCandidates.length,
                        );
                        return;
                      }
                      if (e.key === 'Enter' || e.key === 'Tab') {
                        e.preventDefault();
                        e.stopPropagation();
                        const chosen =
                          mentionCandidates[
                            Math.min(Math.max(0, atActiveIdx), mentionCandidates.length - 1)
                          ];
                        if (chosen) handleSelectMentionNode(chosen);
                        return;
                      }
                      if (e.key === 'Escape') {
                        e.preventDefault();
                        e.stopPropagation();
                        setAtMatch(null);
                        return;
                      }
                    }

                    if (!atMatch && hashMatch) {
                      if (styleMenuRef.current?.handleKeyDown(e)) {
                        e.stopPropagation();
                        return;
                      }
                    }

                    if (!atMatch && slashCandidates.length > 0) {
                      if (e.key === 'ArrowDown') {
                        e.preventDefault();
                        e.stopPropagation();
                        setSlashActiveIdx((i) => (i + 1) % slashCandidates.length);
                        return;
                      }
                      if (e.key === 'ArrowUp') {
                        e.preventDefault();
                        e.stopPropagation();
                        setSlashActiveIdx(
                          (i) => (i - 1 + slashCandidates.length) % slashCandidates.length,
                        );
                        return;
                      }
                      if (e.key === 'Enter' || e.key === 'Tab') {
                        e.preventDefault();
                        e.stopPropagation();
                        const chosen =
                          slashCandidates[
                            Math.min(Math.max(0, slashActiveIdx), slashCandidates.length - 1)
                          ];
                        if (chosen) handleSelectSlashCommand(chosen);
                        return;
                      }
                      if (e.key === 'Escape') {
                        e.preventDefault();
                        e.stopPropagation();
                        setSlashDismissedForDraft(composerDraft);
                        return;
                      }
                    }

                    if (handlePromptHistoryKeyDown(e)) return;

                    if (e.key === 'Enter' && !e.shiftKey) {
                      e.preventDefault();
                      if (uploadingCount > 0) {
                        showToast('素材正在上传中，请稍候片刻再发送', 'info');
                        return;
                      }
                      if (!canSend) return;
                      void submitTaskToReception(composerDraft, { fromComposer: true });
                    }
                  }}
                  rows={1}
                  placeholder={
                    Boolean(approvalRunId) || effectiveRunStatus === 'waiting_approval'
                      ? '待确认生成中，直接发消息可取消上版并按新指令调整…'
                      : '继续描述，输入 / 调用技能，@ 引用节点，# 挂载风格'
                  }
                  className={`max-h-[120px] min-h-[24px] w-full resize-none bg-transparent py-0 text-[14px] leading-6 text-fg placeholder:text-fg-faint outline-none ${
                    hasComposerClearable ? 'pr-7' : ''
                  }`}
                />

                <div
                  onClick={(e) => e.stopPropagation()}
                  className="flex flex-wrap items-center justify-between gap-x-2 gap-y-1.5 border-t border-line pt-2 whitespace-nowrap"
                >
                  <div className="flex min-w-0 flex-wrap items-center gap-1.5">
                    {/* '+' Attachment & MCP Connectors Menu */}
                    <div ref={plusMenuRef} className="relative">
                      {plusPopoverOpen && (
                        <div
                          style={{ zIndex: LAYERS.INLINE_POPOVER }}
                          className="lumen-anim-popover-up-left absolute bottom-full left-0 mb-2 w-60 rounded-[12px] border border-line-strong bg-elevated p-1 text-[12px] text-fg shadow-lm-lg"
                        >
                          <button
                            type="button"
                            onClick={() => {
                              setPlusPopoverOpen(false);
                              fileUploadInputRef.current?.click();
                            }}
                            className="flex w-full items-center gap-2.5 rounded-[8px] px-2.5 py-2 text-left font-medium transition-colors hover:bg-control cursor-pointer"
                          >
                            <Paperclip className="h-4 w-4 shrink-0 text-fg-muted" />
                            <span>上传参考素材</span>
                          </button>
                          <button
                            type="button"
                            onClick={() => {
                              setPlusPopoverOpen(false);
                              openLibraryDrawer(true, 'styles');
                            }}
                            className="flex w-full items-center justify-between gap-2 rounded-[8px] px-2.5 py-2 text-left font-medium transition-colors hover:bg-control cursor-pointer"
                          >
                            <span className="inline-flex items-center gap-2.5">
                              <Palette className="h-4 w-4 shrink-0 text-fg-muted" />
                              <span>导演与美术风格库</span>
                            </span>
                            {composerStyleRefs.length > 0 && (
                              <span className="rounded-[5px] border border-accent/30 bg-accent-soft px-1.5 py-0.5 font-mono text-[11px] leading-none text-accent tabular-nums">
                                {composerStyleRefs.length}
                              </span>
                            )}
                          </button>
                          <div className="my-1 border-t border-line" />
                          <McpPlusMenuSection onCloseMenu={() => setPlusPopoverOpen(false)} />
                        </div>
                      )}
                      <button
                        type="button"
                        aria-haspopup="menu"
                        aria-expanded={plusPopoverOpen}
                        aria-label="上传素材或管理外部连接器"
                        onClick={() => {
                          setPlusPopoverOpen((v) => !v);
                          setModelPopoverOpen(false);
                          setThinkingPopoverOpen(false);
                          setMediaTierPopoverOpen(false);
                          setGenModePopoverOpen(false);
                        }}
                        title="上传素材或管理外部连接器"
                        className={`flex h-7 w-7 items-center justify-center rounded-full border transition-colors cursor-pointer ${
                          plusPopoverOpen
                            ? 'border-line-strong bg-panel text-fg'
                            : 'border-line bg-control/75 text-fg-muted hover:border-line-strong hover:bg-panel hover:text-fg'
                        }`}
                      >
                        <Plus className="h-3.5 w-3.5" />
                      </button>
                    </div>

                    {/* Model Selector */}
                    <div ref={modelMenuRef} className="relative">
                      {modelPopoverOpen && (
                        <div
                          role="listbox"
                          style={{ zIndex: LAYERS.INLINE_POPOVER }}
                          className="lumen-anim-popover-up-left absolute bottom-full left-0 mb-2 w-60 rounded-[10px] border border-line-strong bg-elevated p-1 text-[12px] text-fg shadow-lm-lg"
                        >
                          {agentModels.map((opt) => {
                            const selected = opt.id === agentModel;
                            const optConfigured =
                              !providerStatus.loaded ||
                              isAgentProviderConfigured(opt.id, providerStatus);
                            return (
                              <button
                                key={opt.id}
                                type="button"
                                role="option"
                                aria-selected={selected}
                                title={
                                  optConfigured
                                    ? opt.desc
                                    : `${opt.desc}（${isVolcengineAgentModel(opt.id) ? '需先配置火山方舟 API Key' : '需先配置 DeepSeek API Key'}）`
                                }
                                onClick={() => {
                                  setAgentModel(opt.id);
                                  setModelPopoverOpen(false);
                                }}
                                className={`flex w-full items-center justify-between gap-2 rounded-[7px] px-2.5 py-1.5 text-left cursor-pointer ${
                                  selected
                                    ? 'bg-active font-medium text-fg'
                                    : 'text-fg-muted hover:bg-hover hover:text-fg'
                                }`}
                              >
                                <span className="min-w-0 truncate">
                                  {opt.shortLabel} · {opt.label}
                                </span>
                                <span className="flex shrink-0 items-center gap-1">
                                  {!optConfigured && (
                                    <span className="rounded-[4px] border border-warn/30 bg-warn/10 px-1 py-0.2 text-[10px] font-normal text-warn">
                                      需配 Key
                                    </span>
                                  )}
                                  {selected && <Check className="h-3.5 w-3.5 shrink-0 text-accent" />}
                                </span>
                              </button>
                            );
                          })}
                        </div>
                      )}
                      <button
                        type="button"
                        aria-haspopup="listbox"
                        aria-expanded={modelPopoverOpen}
                        title={`Agent 底座模型：${activeModelOpt.label}（${activeModelOpt.desc}）`}
                        onClick={() => {
                          setModelPopoverOpen((v) => !v);
                          setPlusPopoverOpen(false);
                          setThinkingPopoverOpen(false);
                          setMediaTierPopoverOpen(false);
                          setGenModePopoverOpen(false);
                        }}
                        className="inline-flex h-7 items-center gap-1 rounded-full border border-line bg-control/75 px-2.5 text-[12px] font-medium text-fg-muted hover:border-line-strong hover:bg-panel hover:text-fg cursor-pointer"
                      >
                        <span>{activeModelOpt.shortLabel}</span>
                        <ChevronDown className="h-3 w-3 opacity-70" />
                      </button>
                    </div>

                    {/* Thinking Effort Selector */}
                    <div ref={thinkingMenuRef} className="relative">
                      {thinkingPopoverOpen && (
                        <div
                          style={{ zIndex: LAYERS.INLINE_POPOVER }}
                          className="lumen-anim-popover-up-left absolute bottom-full left-0 mb-2 w-44 rounded-[10px] border border-line-strong bg-elevated p-1 text-[12px] text-fg shadow-lm-lg"
                        >
                          {thinkingLevels.map((opt) => {
                            const selected = opt.id === agentThinkingEffort;
                            return (
                              <button
                                key={opt.id}
                                type="button"
                                title={opt.desc}
                                onClick={() => {
                                  setAgentThinkingEffort(opt.id);
                                  setThinkingPopoverOpen(false);
                                }}
                                className={`flex w-full items-center justify-between gap-2 rounded-[7px] px-2.5 py-1.5 text-left cursor-pointer ${
                                  selected
                                    ? 'bg-active font-medium text-fg'
                                    : 'text-fg-muted hover:bg-hover hover:text-fg'
                                }`}
                              >
                                <span className="inline-flex items-center gap-1.5">
                                  {opt.id === 'auto' ? (
                                    <Sparkles className="h-3.5 w-3.5 text-accent" />
                                  ) : opt.id === 'none' ? (
                                    <TimerOff className="h-3.5 w-3.5 text-fg-faint" />
                                  ) : (
                                    <Timer className="h-3.5 w-3.5 text-fg-faint" />
                                  )}
                                  <span>{opt.label}</span>
                                </span>
                                {selected && <Check className="h-3.5 w-3.5 shrink-0 text-accent" />}
                              </button>
                            );
                          })}
                        </div>
                      )}
                      <button
                        type="button"
                        aria-haspopup="listbox"
                        aria-expanded={thinkingPopoverOpen}
                        onClick={() => {
                          setThinkingPopoverOpen((v) => !v);
                          setPlusPopoverOpen(false);
                          setModelPopoverOpen(false);
                          setMediaTierPopoverOpen(false);
                          setGenModePopoverOpen(false);
                        }}
                        title={`${copy('思考强度','思考強度','Reasoning')} · ${activeThinkingOpt.label} · ${activeThinkingOpt.desc}`}
                        className="inline-flex h-7 items-center gap-1 rounded-full border border-line bg-control/75 px-2.5 text-[12px] font-medium text-fg-muted hover:border-line-strong hover:bg-panel hover:text-fg cursor-pointer"
                      >
                        {activeThinkingOpt.id === 'auto' ? (
                          <Sparkles className="h-3 w-3 text-accent" />
                        ) : activeThinkingOpt.id === 'none' ? (
                          <TimerOff className="h-3 w-3 opacity-75" />
                        ) : (
                          <Timer className="h-3 w-3 opacity-75" />
                        )}
                        <span>{copy('思考','思考','Reasoning')} · {activeThinkingOpt.shortLabel}</span>
                        <ChevronDown className="h-3 w-3 opacity-70" />
                      </button>
                    </div>

                    {/* Media Generation Quality Tier Selector */}
                    <div ref={mediaTierMenuRef} className="relative">
                      {mediaTierPopoverOpen && (
                        <div
                          style={{ zIndex: LAYERS.INLINE_POPOVER }}
                          className="lumen-anim-popover-up-left absolute bottom-full left-0 mb-2 w-44 rounded-[10px] border border-line-strong bg-elevated p-1 text-[12px] text-fg shadow-lm-lg"
                        >
                          {qualityTiers.map((opt) => {
                            const selected = opt.id === mediaQualityTier;
                            return (
                              <button
                                key={opt.id}
                                type="button"
                                title={opt.desc}
                                onClick={() => handleSelectMediaTier(opt.id)}
                                className={`flex w-full items-center justify-between gap-2 rounded-[7px] px-2.5 py-1.5 text-left cursor-pointer ${
                                  selected
                                    ? 'bg-active font-medium text-fg'
                                    : 'text-fg-muted hover:bg-hover hover:text-fg'
                                }`}
                              >
                                <span className="inline-flex min-w-0 items-center gap-1.5 truncate">
                                  {opt.id === 'economy' ? (
                                    <Zap className="h-3.5 w-3.5 shrink-0 text-ok" />
                                  ) : opt.id === 'quality' ? (
                                    <Gem className="h-3.5 w-3.5 shrink-0 text-fg-muted" />
                                  ) : (
                                    <Layers className="h-3.5 w-3.5 shrink-0 text-accent" />
                                  )}
                                  <span className="truncate">{opt.label}</span>
                                </span>
                                {selected && <Check className="h-3.5 w-3.5 shrink-0 text-accent" />}
                              </button>
                            );
                          })}
                        </div>
                      )}
                      <button
                        type="button"
                        aria-haspopup="listbox"
                        aria-expanded={mediaTierPopoverOpen}
                        onClick={() => {
                          setMediaTierPopoverOpen((v) => !v);
                          setPlusPopoverOpen(false);
                          setModelPopoverOpen(false);
                          setThinkingPopoverOpen(false);
                          setGenModePopoverOpen(false);
                        }}
                        title={`${copy('默认选模策略','預設模型選擇','Model selection')} · ${activeMediaTierOpt.label} · ${activeMediaTierOpt.desc}`}
                        className={`inline-flex h-7 items-center gap-1 rounded-full border px-2.5 text-[12px] font-medium cursor-pointer ${
                          activeMediaTierOpt.id === 'economy'
                            ? 'border-ok/35 bg-ok/10 text-ok hover:bg-ok/16'
                            : 'border-line bg-control/75 text-fg-muted hover:border-line-strong hover:bg-panel hover:text-fg'
                        }`}
                      >
                        {activeMediaTierOpt.id === 'economy' ? (
                          <Zap className="h-3 w-3 shrink-0" />
                        ) : activeMediaTierOpt.id === 'quality' ? (
                          <Gem className="h-3 w-3 shrink-0 text-fg-muted" />
                        ) : (
                          <Layers className="h-3 w-3 shrink-0 text-accent" />
                        )}
                        <span>{copy('选模','選模','Model')} · {activeMediaTierOpt.shortLabel}</span>
                        <ChevronDown className="h-3 w-3 opacity-70" />
                      </button>
                    </div>

                    {/* Execution Confirmation Mode Selector */}
                    <GenerationModeChip
                      open={genModePopoverOpen}
                      variant="floating"
                      onToggle={() => {
                        setGenModePopoverOpen((v) => !v);
                        setPlusPopoverOpen(false);
                        setMediaTierPopoverOpen(false);
                        setModelPopoverOpen(false);
                        setThinkingPopoverOpen(false);
                      }}
                      onClose={() => setGenModePopoverOpen(false)}
                    />

                    {/* Web Search Toggle */}
                    <button
                      type="button"
                      aria-pressed={agentWebSearch}
                      onClick={() => setAgentWebSearch(!agentWebSearch)}
                      title="开启后支持实时联网检索"
                      className={`inline-flex h-7 items-center gap-1 rounded-full border px-2.5 text-[12px] font-medium cursor-pointer ${
                        agentWebSearch
                          ? 'border-accent/35 bg-accent-soft text-accent'
                          : 'border-line bg-control/75 text-fg-muted hover:border-line-strong hover:bg-panel hover:text-fg'
                      }`}
                    >
                      <Globe className="h-3 w-3" />
                      <span>联网</span>
                    </button>
                  </div>

                  <div className="ml-auto flex shrink-0 items-center gap-1">
                    <Tooltip label="上传参考素材">
                      <IconButton
                        size="sm"
                        aria-label="上传参考素材"
                        onClick={() => fileUploadInputRef.current?.click()}
                      >
                        <Paperclip className="h-3.5 w-3.5" />
                      </IconButton>
                    </Tooltip>

                    <Tooltip label="框选批注" shortcut="A">
                      <IconButton
                        size="sm"
                        aria-label="框选批注"
                        onClick={handleStartCircleToAgent}
                      >
                        <PenTool className="h-3.5 w-3.5" />
                      </IconButton>
                    </Tooltip>

                    <Tooltip label="语音输入">
                      <IconButton
                        size="sm"
                        aria-label="语音输入"
                        active={dictating}
                        onClick={handleToggleDictation}
                        className={dictating ? '!bg-danger !text-white animate-pulse' : ''}
                      >
                        <Mic className="h-3.5 w-3.5" />
                      </IconButton>
                    </Tooltip>

                    <Tooltip label="展开 Agent 面板" shortcut={shortcut('Ctrl+J')}>
                      <button
                        type="button"
                        onClick={() => {
                          setExpanded(false);
                          setReceptionOpen(true);
                        }}
                        className="inline-flex h-7 items-center gap-1 rounded-full border border-line bg-control/75 px-2.5 text-[12px] font-medium text-fg-muted hover:border-line-strong hover:bg-panel hover:text-fg cursor-pointer"
                      >
                        <PanelRightOpen className="h-3.5 w-3.5" />
                        <span>展开面板</span>
                        <Kbd className="hidden sm:inline-flex">{shortcut('Ctrl+J')}</Kbd>
                      </button>
                    </Tooltip>

                    {hasActualLiveRun && (
                      <Tooltip label="停止">
                        <button
                          type="button"
                          disabled={stoppingRun}
                          aria-label="停止"
                          onClick={() => void handleStopRun()}
                          className="lm-press ml-0.5 inline-flex h-8 w-8 shrink-0 items-center justify-center rounded-full border border-line-strong bg-control text-fg shadow-lm-sm transition-colors hover:bg-hover disabled:pointer-events-none disabled:opacity-45 cursor-pointer"
                        >
                          <Square className="h-3 w-3 fill-current" />
                        </button>
                      </Tooltip>
                    )}

                    {(!hasActualLiveRun || composerDraft.trim().length > 0) && (
                      <button
                        type="button"
                        disabled={!canSend}
                        title={hasActualLiveRun ? '发送插话（将在下一步处理）' : '发送 (Enter) · 对话和只读分析也可能产生模型费用'}
                        aria-label="发送"
                        onClick={(e) => {
                          e.stopPropagation();
                          void submitTaskToReception(composerDraft, { fromComposer: true });
                        }}
                        className="lm-press ml-0.5 inline-flex h-8 w-8 shrink-0 items-center justify-center rounded-full bg-cta text-cta-fg shadow-lm-cta transition-all hover:bg-cta-hover disabled:pointer-events-none disabled:opacity-45 cursor-pointer"
                      >
                        <ArrowUp className="h-4 w-4" strokeWidth={2} aria-hidden="true" />
                      </button>
                    )}
                  </div>
                </div>
              </div>
            )}
          </div>
        ))}
    </>
  );
});

/**
 * Lightweight outer shell (`FE-A-P0-2`).
 * When `receptionOpen === true`, ONLY mounts `ViewportSuggestionPill` + `StandaloneComposerBanner`
 * and holds in-flight `pendingLaunchByThreadRef` — with ZERO subscription to `streamingByThread`,
 * `composerDraft`, or `nodes`.
 */
export const BottomTaskComposer = memo(function BottomTaskComposer({
  onFocusNode,
  getViewportCenter,
}: BottomTaskComposerProps) {
  const receptionOpen = useCanvasStore((s) => s.receptionOpen);
  const activeCanvasId = useCanvasStore((s) => s.activeCanvasId);

  const composerRootRef = useRef<HTMLDivElement | null>(null);
  const pendingLaunchByThreadRef = useRef<Map<string, string>>(new Map());
  const cancelledLaunchIdsRef = useRef<Set<string>>(new Set());
  const uploadedAttachmentsByNodeIdRef = useRef<Map<string, MessageAttachmentItem>>(new Map());

  useEffect(() => {
    uploadedAttachmentsByNodeIdRef.current.clear();
  }, [activeCanvasId]);

  const handleRetryPrompt = useCallback(
    async (info: SubmittedPrompt, bypassByok = false): Promise<void> => {
      const cvs = useCanvasStore.getState();
      const rt = useRuntimeStore.getState();
      if (!cvs.canEditActiveCanvas) {
        rt.showToast('当前画布为只读浏览模式', 'warning');
        return;
      }
      const clean = (info.text || '').trim();
      const submissionSession = getSessionGeneration();
      const originCanvasId = cvs.activeCanvasId;
      if (!clean || !originCanvasId || info.canvasId !== originCanvasId) return;
      const targetThreadId = info.threadId;
      if (!targetThreadId || !cvs.threads.some((t) => t.id === targetThreadId)) {
        rt.showToast('原会话已经移除，无法重发', 'warning');
        return;
      }

      const curProvider = rt.providerStatus;
      const curAgentModel = usePreferencesStore.getState().agentModel;
      const setupHint = agentSetupHint(curAgentModel, curProvider);
      if (!bypassByok && setupHint) {
        rt.setPendingByokAction(() => handleRetryPrompt(info, true));
        rt.showToast(setupHint, 'info');
        rt.openSettingsModal(true, 'providers');
        return;
      }

      const targetRunState = targetThreadId ? rt.activeRunsByThread[targetThreadId] : undefined;
      const targetHasLiveRun = Boolean(
        targetThreadId &&
          (useChatStreamStore.getState().streamingByThread[targetThreadId] ||
            (targetRunState?.status &&
              targetRunState.status !== 'completed' &&
              targetRunState.status !== 'failed' &&
              targetRunState.status !== 'cancelled' &&
              targetRunState.status !== 'stopped')),
      );

      const selIds = info.selectedNodeIds ?? [];
      const focusedIds = info.focusedNodeIds ?? [];
      const anchor = info.pointAnchor ?? null;
      const wireAttachments = info.attachments ? info.attachments.map((att) => ({ ...att })) : [];
      const rawAnnotations =
        info.rawAnnotations && info.rawAnnotations.length > 0 ? info.rawAnnotations : undefined;
      const retryCommentIds =
        info.commentIds && info.commentIds.length > 0 ? info.commentIds : undefined;
      const referencedCharacterIds = info.characterIds ?? [];
      const retryStyleRefs =
        info.styleRefs && info.styleRefs.length > 0
          ? info.styleRefs
          : info.styleCardIds && info.styleCardIds.length > 0
            ? buildFallbackStyleRefs(info.styleCardIds, info.styleTitles)
            : [];
      const retryStyleCardIds =
        retryStyleRefs.length > 0
          ? retryStyleRefs.map((r) => r.style_id)
          : (info.styleCardIds ?? []).slice(0, 3);
      const retryStyleTitles =
        retryStyleRefs.length > 0
          ? retryStyleRefs.map((r) => r.title)
          : (info.styleTitles ?? []).slice(0, 3);

      const launchId = `launch_${Date.now()}_${Math.random().toString(36).slice(2, 8)}`;
      const launchKey = targetThreadId || '__default__';
      pendingLaunchByThreadRef.current.set(launchKey, launchId);
      rt.clearPendingLaunchCancelled(launchKey);
      rt.rememberPrompt({ ...info, launchId, runId: undefined, retryOf: info.runId || info.launchId });

      const tempMsgId = `msg_u_${Date.now()}`;
      if (targetThreadId) {
        rt.clearThreadSuggestions(targetThreadId);
        rt.appendThreadMessage(targetThreadId, {
          id: tempMsgId,
          role: 'user',
          retryOf: info.runId || info.launchId,
          content: clean,
          isOptimistic: true,
          selectedNodeIds: selIds,
          focusedNodeIds: focusedIds.length > 0 ? focusedIds : undefined,
          ...(wireAttachments.length > 0 ? { attachments: wireAttachments } : {}),
          pointAnchor: anchor ?? undefined,
          characterIds: referencedCharacterIds.length > 0 ? referencedCharacterIds : undefined,
          ...(retryStyleRefs.length > 0 ? { styleRefs: retryStyleRefs } : {}),
          ...(retryStyleCardIds.length > 0 ? { styleCardIds: retryStyleCardIds } : {}),
          ...(retryStyleTitles.length > 0 ? { styleTitles: retryStyleTitles } : {}),
          ...(retryCommentIds ? { commentIds: retryCommentIds } : {}),
          ...(rawAnnotations
            ? { rawAnnotations, annotationCount: rawAnnotations.length }
            : {}),
          createdAt: new Date().toISOString(),
        });
        if (!targetHasLiveRun) {
          rt.startThreadStreaming(targetThreadId, 'pending');
        }
      }

      placeAgentCursorForSend({
        pointAnchor: anchor,
        nodeIds: selIds.length > 0 ? selIds : focusedIds,
        fallbackPos: getViewportCenter(),
      });
      rt.setComposerBanner({
        kind: 'delivered',
        agentText: 'Agent 已收到你的指令，正在规划处理…',
      });

      try {
        await flushPendingNodeMutations();
        if (submissionSession !== getSessionGeneration()) return;
        const rtPreFlight = useRuntimeStore.getState();
        if (
          useCanvasStore.getState().activeCanvasId !== originCanvasId ||
          !useCanvasStore.getState().threads.some((t) => t.id === targetThreadId) ||
          cancelledLaunchIdsRef.current.has(launchId) ||
          rtPreFlight.isPendingLaunchCancelled(launchKey, launchId)
        ) {
          if (useCanvasStore.getState().activeCanvasId === originCanvasId && targetThreadId) {
            rtPreFlight.removeThreadMessage(targetThreadId, tempMsgId);
            if (!targetHasLiveRun) {
              rtPreFlight.clearThreadStreaming(targetThreadId, 'pending');
            }
          }
          return;
        }
        const effectiveGenMode = resolveEffectiveGenerationMode(
          useCanvasStore.getState().canvasSettings.generation_mode,
          useAuthStore.getState().user?.preferences?.generation_mode,
          usePreferencesStore.getState().generationMode,
        );
        const res = await triggerReceptionRun(originCanvasId, clean, {
          retryOfRunId: info.runId,
          threadId: targetThreadId || undefined,
          selectedNodeIds: selIds,
          focusedNodeIds: focusedIds,
          generationMode: effectiveGenMode,
          ...(wireAttachments.length > 0
            ? { attachments: wireAttachments as unknown as Record<string, unknown>[] }
            : {}),
          pointAnchor: anchor,
          viewportRect: resolveViewportFlowRect(),
          ...(referencedCharacterIds.length > 0 ? { characterIds: referencedCharacterIds } : {}),
          ...(retryStyleCardIds.length > 0 ? { styleCardIds: retryStyleCardIds } : {}),
          ...(retryCommentIds ? { commentIds: retryCommentIds } : {}),
          ...(rawAnnotations ? { annotations: rawAnnotations } : {}),
        });
        if (submissionSession !== getSessionGeneration()) return;
        const resolvedTid = res.thread_id || targetThreadId;
        const rtNow = useRuntimeStore.getState();
        rtNow.bindPromptRun(launchId, res);
        const launchCancelled =
          cancelledLaunchIdsRef.current.has(launchId) ||
          rtNow.isPendingLaunchCancelled(launchKey, launchId) ||
          Boolean(
            resolvedTid &&
              resolvedTid !== launchKey &&
              rtNow.isPendingLaunchCancelled(resolvedTid, launchId),
          );
        const canvasChanged = useCanvasStore.getState().activeCanvasId !== originCanvasId;
        if (launchCancelled) {
          if (res.run_id) {
            markRunTerminated(res.run_id);
            void stopReceptionRunApi(originCanvasId, res.run_id).catch(() => {});
          }
          if (!canvasChanged && res.message_id && resolvedTid) {
            rtNow.reconcileUserMessageId(resolvedTid, tempMsgId, res.message_id);
          }
          return;
        }
        if (canvasChanged) return;
        rtNow.dismissFloatingAgentCard();
        if (res.thread_title && res.thread_id) {
          useCanvasStore.getState().updateThreadTitle(res.thread_id, res.thread_title);
        }
        if (res.message_id && resolvedTid) {
          rtNow.reconcileUserMessageId(resolvedTid, tempMsgId, res.message_id);
        }
        if (res.status === 'queued') {
          if (!targetHasLiveRun) {
            if (targetThreadId) rtNow.clearThreadStreaming(targetThreadId, 'pending');
            if (resolvedTid && resolvedTid !== targetThreadId) {
              rtNow.clearThreadStreaming(resolvedTid, 'pending');
            }
          }
          rtNow.showToast('已排队，将在下一步处理你的插话', 'info');
          rtNow.setComposerBanner({
            kind: 'delivered',
            agentText: '已排队，将在下一步处理你的插话',
          });
        } else {
          if (resolvedTid && res.run_id) {
            rtNow.startThreadStreaming(resolvedTid, res.run_id);
          }
          rtNow.setActiveRun(res.run_id, res.status, resolvedTid || undefined);
        }
      } catch (err) {
        if (submissionSession !== getSessionGeneration() || useCanvasStore.getState().activeCanvasId !== originCanvasId) return;
        const errMsg = err instanceof Error ? err.message : '发送失败，请重试';
        const rtErr = useRuntimeStore.getState();
        if (targetThreadId && !targetHasLiveRun) {
          rtErr.clearThreadStreaming(targetThreadId, 'pending');
        }
        rtErr.setComposerBanner({ kind: 'error', retry: { launchId }, text: errMsg });
        if (targetThreadId) {
          rtErr.appendThreadMessage(targetThreadId, {
            id: `msg_u_err_${Date.now()}`,
            role: 'assistant',
            isError: true, launchId,
            content: errMsg,
            createdAt: new Date().toISOString(),
          });
        }
      } finally {
        cancelledLaunchIdsRef.current.delete(launchId);
        if (pendingLaunchByThreadRef.current.get(launchKey) === launchId) {
          pendingLaunchByThreadRef.current.delete(launchKey);
        }
      }
    },
    [getViewportCenter],
  );

  const handleBannerRetry = useCallback(
    (info: SubmittedPrompt) => {
      void handleRetryPrompt(info);
    },
    [handleRetryPrompt],
  );

  return (
    <div
      ref={composerRootRef}
      style={{ zIndex: LAYERS.CANVAS_FLOATING }}
      className="pointer-events-none absolute inset-x-0 bottom-5 @max-[1180px]/stage:bottom-14 flex max-h-[calc(100dvh-68px)] @max-[1180px]/stage:max-h-[calc(100dvh-104px)] flex-col items-center justify-end gap-2 px-4"
    >
      {/* 0. Non-intrusive Viewport Suggestion Pill */}
      <ViewportSuggestionPill />

      {receptionOpen ? (
        <StandaloneComposerBanner
          receptionOpen
          onFocusNode={onFocusNode}
          onRetryPrompt={handleBannerRetry}
        />
      ) : (
        <ActiveBottomTaskComposer
          onFocusNode={onFocusNode}
          getViewportCenter={getViewportCenter}
          composerRootRef={composerRootRef}
          pendingLaunchByThreadRef={pendingLaunchByThreadRef}
          cancelledLaunchIdsRef={cancelledLaunchIdsRef}
          uploadedAttachmentsByNodeIdRef={uploadedAttachmentsByNodeIdRef}
          onRetryPrompt={handleBannerRetry}
        />
      )}
    </div>
  );
});
