import {
  memo,
  type MutableRefObject,
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from 'react';
import { useVirtualizer } from '@tanstack/react-virtual';
import {
  ArrowDown,
  ArrowUp,
  Brain,
  Check,
  ChevronDown,
  FastForward,
  Gem,
  Globe,
  Hand,
  Layers,
  Loader2,
  Lock,
  MessageSquare,
  Mic,
  Palette,
  PanelRightClose,
  Pencil,
  Plus,
  ShieldCheck,
  SlidersHorizontal,
  Sparkles,
  Square,
  SquareDashedMousePointer,
  Timer,
  TimerOff,
  Trash2,
  Upload,
  UserRound,
  X,
  Zap,
} from 'lucide-react';
import {
  approveRunGenerationsApi,
  buildUploadedNodeOutput,
  compactThreadMemoryApi,
  confirmAgentActionApi,
  deleteQueuedSteerApi,
  downloadBatchZipApi,
  fetchCanvasRuntimeSnapshot,
  fetchThreadMessagesApi,
  rejectRunGenerationsApi,
  revertReceptionRunApi,
  stopReceptionRunApi,
  triggerCanvasReceptionRun as triggerReceptionRun,
  updateUserPreferencesApi,
  uploadAssetApi,
} from '@/api';
import {
  DrawerDeleteConfirmationCards,
  formatConfirmResolvedToast,
  isStaleConfirmationError,
  type SelectiveApproveOptions,
} from '@/components/chat/ApprovalCards';
import { McpPlusMenuSection } from '@/components/common/McpPlusMenuSection';
import {
  ChatMessageCard,
  type SendPromptOptions,
} from '@/components/chat/ChatMessageCard';
import { ChatTimelineMinimap } from '@/components/chat/ChatTimelineMinimap';
import {
  AgentSignalBars,
  formatTokens,
} from '@/components/chat/chatHelpers';
import {
  type AttachedComposerFile,
  ComposerAttachmentStrip,
  type UploadedAssetPayload,
} from '@/components/chat/ComposerAttachmentStrip';
import {
  CanvasMemoryPopover,
  getMemoryScopeBannerLabel,
  undoSavedMemory,
} from '@/components/chat/CanvasMemoryPopover';
import { ContextMeter } from '@/components/chat/ContextMeter';
import { usePromptHistory } from '@/components/chat/usePromptHistory';
import {
  ClientActionButtons,
  LiveStreamProgressCard,
  TaskBoardPanel,
} from '@/components/chat/TaskProgressPanel';
import { useVoiceAsr } from '@/components/chat/useVoiceAsr';
import {
  type AtMentionCandidate,
  AtMentionMenu,
  type AtMentionMatch,
  buildAtMentionCandidates,
  buildMentionRightGuard,
  countMentionOccurrences,
  detectAtMentionAtCursor,
  spliceAtMention,
  stripSingleMentionTokenFromText,
} from '@/components/common/AtMentionMenu';
import { ConfirmDialogModal } from '@/components/common/ConfirmDialogModal';
import { GenerationModeChip } from '@/components/common/GenerationModeChip';
import { LumenLogo } from '@/components/common/LumenLogo';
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
  warmStyleMentionCache,
} from '@/components/common/StyleMentionMenu';
import { Button, IconButton, Tooltip } from '@/components/ui';
import {
  DEFAULT_GENERATION_MODE,
  GENERATION_MODE_OPTIONS,
  isAgentProviderConfigured,
  isVolcengineAgentModel,
} from '@/config/agentPreferences';
import {
  AGENT_MODEL_OPTIONS,
  AGENT_THINKING_OPTIONS,
  MEDIA_QUALITY_TIER_OPTIONS,
  type MediaQualityTier,
} from '@/config/models';
import { useEscapeLayer } from '@/hooks/useEscapeLayer';
import { resolveActiveCanvasUploadSpace } from '@/lib/canvasUpload';
import { useI18n } from '@/lib/i18n';
import { LAYERS } from '@/lib/layers';
import {
  resolveEffectiveGenerationMode,
  switchGenerationMode,
} from '@/lib/generationModeSync';
import { validateMediaUploadFile } from '@/lib/mediaTools';
import {
  findNonOverlappingPosition,
  resolveViewportFlowCenter,
  resolveViewportFlowRect,
} from '@/lib/viewportGeometry';
import { useAuthStore } from '@/store/useAuthStore';
import {
  flushPendingNodeMutations,
  mergeActiveCharacterCards,
  runWithoutTemporalHistory,
  useCanvasStore,
} from '@/store/useCanvasStore';
import { useChatStreamStore } from '@/store/useChatStreamStore';
import { usePreferencesStore } from '@/store/usePreferencesStore';
import {
  buildFallbackStyleRefs,
  isOptimisticUserMessage,
  isRunTerminated,
  markRunTerminated,
  parseChangesetSummary,
  parseServerThreadMessage,
  placeAgentCursorForSend,
  type QueuedSteerItem,
  resolveThreadIdForRun,
  type SettingsSection,
  useRuntimeStore,
} from '@/store/useRuntimeStore';
import {
  type AgentClientAction,
  type CharacterCardItem,
  DEFAULT_CONTEXT_WINDOW,
  DEFAULT_LIMIT_TOKENS,
  DEFAULT_PRECOMPACT_TOKENS,
  type GenerationAutonomy,
  type LumenNode,
  type MessageAttachmentItem,
  type NodeModality,
  type ReceptionMessage,
  type SelectedStyleRef,
  type StyleCardItem,
  type TaskBoardItem,
} from '@/types/canvas';

const EMPTY_REACTIONS: string[] = [];
const EMPTY_MESSAGES: ReceptionMessage[] = [];
const EMPTY_STR_ARR: string[] = [];
const EMPTY_STYLE_REFS: SelectedStyleRef[] = [];
const EMPTY_STR_SET = new Set<string>();
const VIRTUALIZE_THRESHOLD = 45;

function getNodeLatestTimestamp(node: LumenNode): number {
  if (node.type !== 'mediaNode') return 0;
  const versions = node.data.output?.versions;
  if (!versions || versions.length === 0) return 0;
  for (let i = versions.length - 1; i >= 0; i -= 1) {
    const raw = versions[i]?.created_at;
    if (raw) {
      const ts = Date.parse(raw);
      if (Number.isFinite(ts)) return ts;
    }
  }
  return 0;
}

function shouldPreferNodeForTitle(
  candidate: LumenNode,
  candIdx: number,
  existing: LumenNode,
  existIdx: number,
  selectedSet: Set<string>,
): boolean {
  const candSel = selectedSet.has(candidate.id) || Boolean(candidate.selected);
  const existSel = selectedSet.has(existing.id) || Boolean(existing.selected);
  if (candSel !== existSel) return candSel;

  const candTs = getNodeLatestTimestamp(candidate);
  const existTs = getNodeLatestTimestamp(existing);
  if (candTs !== existTs) return candTs > existTs;

  const candHasOutput =
    candidate.type === 'mediaNode' &&
    Boolean(candidate.data.output?.url || candidate.data.output?.text);
  const existHasOutput =
    existing.type === 'mediaNode' &&
    Boolean(existing.data.output?.url || existing.data.output?.text);
  if (candHasOutput !== existHasOutput) return candHasOutput;

  return candIdx >= existIdx;
}

function escapeMentionPattern(raw: string): string {
  return raw.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
}

function resolvePromptCharacterIds(
  text: string,
  cards: CharacterCardItem[],
  composerPickedIds: string[],
  retryIds?: string[],
): string[] {
  const resolved = new Set<string>();
  for (const rid of retryIds ?? []) {
    if (rid) resolved.add(rid);
  }
  if (!text.trim() || cards.length === 0) {
    return Array.from(resolved);
  }

  const pickedSet = new Set(composerPickedIds);
  const tokenEntries: { token: string; cardId: string; isPrimary: boolean }[] = [];
  for (const card of cards) {
    if (!card?.id) continue;
    const primary = (card.name || '').trim().replace(/^@+/, '');
    if (primary) {
      tokenEntries.push({ token: primary, cardId: card.id, isPrimary: true });
    }
    for (const rawAlias of card.aliases ?? []) {
      const alias = (rawAlias || '').trim().replace(/^@+/, '');
      if (alias && alias.toLowerCase() !== primary.toLowerCase()) {
        tokenEntries.push({ token: alias, cardId: card.id, isPrimary: false });
      }
    }
  }
  if (tokenEntries.length === 0) {
    return Array.from(resolved);
  }

  tokenEntries.sort((a, b) => {
    if (b.token.length !== a.token.length) return b.token.length - a.token.length;
    const aPicked = Number(pickedSet.has(a.cardId));
    const bPicked = Number(pickedSet.has(b.cardId));
    if (bPicked !== aPicked) return bPicked - aPicked;
    return Number(b.isPrimary) - Number(a.isPrimary);
  });

  const tokenToCardId = new Map<string, string>();
  for (const entry of tokenEntries) {
    const lower = entry.token.toLowerCase();
    if (!tokenToCardId.has(lower)) {
      tokenToCardId.set(lower, entry.cardId);
    }
  }

  const claimed = new Array<boolean>(text.length).fill(false);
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

  const orderedTokens = Array.from(tokenToCardId.keys());
  const atAltPattern = orderedTokens
    .map((tok) => `${escapeMentionPattern(tok)}${buildMentionRightGuard(tok)}`)
    .join('|');
  if (atAltPattern) {
    const atRe = new RegExp(`@(${atAltPattern})`, 'gi');
    let m: RegExpExecArray | null;
    while ((m = atRe.exec(text)) !== null) {
      const start = m.index;
      const end = start + m[0].length;
      if (isClaimed(start, end)) continue;
      const cid = tokenToCardId.get((m[1] || '').toLowerCase());
      if (cid) {
        claim(start, end);
        resolved.add(cid);
      }
    }
  }

  const delimAltPattern = orderedTokens.map((tok) => escapeMentionPattern(tok)).join('|');
  if (delimAltPattern) {
    for (const pat of [
      `\\[(${delimAltPattern})\\]`,
      `「(${delimAltPattern})」`,
      `【(${delimAltPattern})】`,
    ]) {
      const delimRe = new RegExp(pat, 'gi');
      let m: RegExpExecArray | null;
      while ((m = delimRe.exec(text)) !== null) {
        const start = m.index;
        const end = start + m[0].length;
        if (isClaimed(start, end)) continue;
        const cid = tokenToCardId.get((m[1] || '').toLowerCase());
        if (cid) {
          claim(start, end);
          resolved.add(cid);
        }
      }
    }
  }

  // Fallback for composer-picked characters ONLY against unclaimed text spans
  if (pickedSet.size > 0) {
    for (const { token, cardId } of tokenEntries) {
      if (!pickedSet.has(cardId)) continue;
      const escaped = escapeMentionPattern(token);
      const leftGuard = /^[A-Za-z0-9_]/.test(token) ? '(?<![A-Za-z0-9_])' : '';
      const rightGuard = buildMentionRightGuard(token);
      const tokRe = new RegExp(`${leftGuard}${escaped}${rightGuard}`, 'gi');
      let m: RegExpExecArray | null;
      while ((m = tokRe.exec(text)) !== null) {
        const start = m.index;
        const end = start + m[0].length;
        if (!isClaimed(start, end)) {
          claim(start, end);
          resolved.add(cardId);
        }
      }
    }
  }

  return Array.from(resolved);
}

function hasCharacterAtMentionInText(text: string, card: CharacterCardItem | undefined): boolean {
  if (!text || !card) return false;
  const tokens: string[] = [];
  const primary = (card.name || '').trim().replace(/^@+/, '').trim();
  if (primary) tokens.push(primary);
  if (Array.isArray(card.aliases)) {
    for (const rawAlias of card.aliases) {
      const clean = typeof rawAlias === 'string' ? rawAlias.trim().replace(/^@+/, '').trim() : '';
      if (clean) tokens.push(clean);
    }
  }
  for (const tok of tokens) {
    const re = new RegExp(`@${escapeMentionPattern(tok)}${buildMentionRightGuard(tok)}`, 'i');
    if (re.test(text)) return true;
  }
  return false;
}

function isDefaultReceptionTitle(title?: string | null): boolean {
  return (
    !title ||
    title === '总台' ||
    title === '總台' ||
    title === '主对话' ||
    title === '主對話' ||
    title === 'Agent'
  );
}

interface DrawerComposerBridge {
  getAttachedFiles: () => AttachedComposerFile[];
  getComposerCharacterIds: () => string[];
  addComposerCharacterIds: (ids: string[]) => void;
  getEffectiveRefIds: () => string[];
  getAmbientSelectedIds: () => string[];
  getAwaitingSendUploads: () => boolean;
  setAwaitingSendUploads: (v: boolean) => void;
  startSingleFileUpload: (itemId: string, file: File) => Promise<UploadedAssetPayload | null>;
  consumeUploadedFiles: (sentIds: Set<string>) => void;
  resetAfterComposerSend: () => void;
  stopDictation: (opts?: { discardPending?: boolean }) => void;
  setInputDraft: (text: string) => void;
  focusTextarea: () => void;
}

interface LiveStreamSectionProps {
  receptionOpen: boolean;
  currentThreadId: string;
  isRunBusy: boolean;
  threadRunStatus: string | null;
  threadRunId: string | null;
  showTaskBoardInCurrent: boolean;
  approvingRunId: string | null;
  rejectingRunId: string | null;
  onApproveRun: (runId: string, opts?: SelectiveApproveOptions) => void;
  onRejectRun: (runId: string) => void;
  nodesById: Map<string, LumenNode>;
  nodesByTitle: Map<string, LumenNode>;
  onFocusNode: (nodeId: string) => void;
  onPreviewNode: (nodeId: string) => void;
  onSendPrompt: (
    text: string,
    explicitNodeIds?: string[],
    opts?: SendPromptOptions,
  ) => Promise<boolean | void> | boolean | void;
  onOpenSettings: (section: SettingsSection) => void;
  visibleQueuedSteers: QueuedSteerItem[];
  busySteerId: string | null;
  onRecallSteer: (steer: QueuedSteerItem) => void;
  onRemoveSteer: (steer: QueuedSteerItem) => void;
  downloadingActionKey: string | null;
  onClientAction: (act: AgentClientAction, key: string) => void;
  readOnly: boolean;
  onStreamContentChange: () => void;
}

/**
 * Isolated leaf subscriber for `useChatStreamStore` (`FE-A-P0-1`, `FE-A-P0-2`).
 * - When `!receptionOpen`, returns `null` with zero store subscription to streaming deltas
 *   and zero `scrollHeight` reads.
 * - When `receptionOpen`, 6–20Hz token deltas re-render ONLY this leaf component, never
 *   the 3,800-line `MainChatDrawer` or its message list.
 */
const LiveStreamSection = memo(function LiveStreamSection({
  receptionOpen,
  currentThreadId,
  isRunBusy,
  threadRunStatus,
  threadRunId,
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
  downloadingActionKey,
  onClientAction,
  readOnly,
  onStreamContentChange,
}: LiveStreamSectionProps) {
  const activeStream = useChatStreamStore((s) =>
    receptionOpen && currentThreadId ? s.streamingByThread[currentThreadId] : undefined,
  );
  const effectiveRunId = threadRunId ?? activeStream?.runId ?? null;
  const activeRunCost = useRuntimeStore((s) =>
    receptionOpen && effectiveRunId ? s.runCostByRunId[effectiveRunId] : undefined,
  );
  const [liveThinkingOpen, setLiveThinkingOpen] = useState(true);
  const runStreamKey = activeStream
    ? `${currentThreadId}:${effectiveRunId ?? 'pending'}:${activeStream.startedAt}`
    : '';
  const prevRunStreamKeyRef = useRef('');
  const manualThinkingToggledKeyRef = useRef<string | null>(null);
  const autoCollapsedThinkingKeyRef = useRef<string | null>(null);
  const pendingAutoCollapseScrollRef = useRef(false);

  const toggleLiveThinking = useCallback(() => {
    if (runStreamKey) {
      manualThinkingToggledKeyRef.current = runStreamKey;
    }
    setLiveThinkingOpen((v) => !v);
  }, [runStreamKey]);

  const renderLiveClientActions = useCallback(
    () => (
      <ClientActionButtons
        actions={activeStream?.clientActions ?? []}
        keyPrefix="live"
        downloadingActionKey={downloadingActionKey}
        onClientAction={onClientAction}
        readOnly={readOnly}
      />
    ),
    [activeStream?.clientActions, downloadingActionKey, onClientAction, readOnly],
  );

  useLayoutEffect(() => {
    if (!runStreamKey) {
      prevRunStreamKeyRef.current = '';
      manualThinkingToggledKeyRef.current = null;
      autoCollapsedThinkingKeyRef.current = null;
      pendingAutoCollapseScrollRef.current = false;
      return;
    }
    if (prevRunStreamKeyRef.current !== runStreamKey) {
      prevRunStreamKeyRef.current = runStreamKey;
      pendingAutoCollapseScrollRef.current = false;
      setLiveThinkingOpen(true);
    }
  }, [runStreamKey]);

  useLayoutEffect(() => {
    if (!receptionOpen || !activeStream) return;
    if (
      runStreamKey &&
      activeStream.thinking &&
      activeStream.text &&
      activeStream.text.trim().length > 0 &&
      manualThinkingToggledKeyRef.current !== runStreamKey &&
      autoCollapsedThinkingKeyRef.current !== runStreamKey
    ) {
      autoCollapsedThinkingKeyRef.current = runStreamKey;
      pendingAutoCollapseScrollRef.current = true;
      setLiveThinkingOpen(false);
      return;
    }
    onStreamContentChange();
  }, [
    receptionOpen,
    runStreamKey,
    activeStream,
    activeStream?.text,
    activeStream?.thinking,
    activeStream?.steps.length,
    activeStream?.clientActions?.length,
    activeStream?.suggestions?.length,
    onStreamContentChange,
  ]);

  useLayoutEffect(() => {
    if (pendingAutoCollapseScrollRef.current && !liveThinkingOpen) {
      pendingAutoCollapseScrollRef.current = false;
      if (receptionOpen) {
        onStreamContentChange();
      }
    }
  }, [liveThinkingOpen, receptionOpen, onStreamContentChange]);

  if (!receptionOpen || (!activeStream && !isRunBusy)) {
    return null;
  }

  const liveCostWarn = Boolean(
    activeRunCost &&
      activeRunCost.budgetCny &&
      activeRunCost.budgetCny > 0 &&
      activeRunCost.spentCny / activeRunCost.budgetCny >= 0.8,
  );

  return (
    <LiveStreamProgressCard
      threadRunStatus={threadRunStatus ?? (activeStream ? 'running' : null)}
      threadRunId={effectiveRunId}
      activeStream={activeStream}
      activeRunCost={activeRunCost}
      liveCostWarn={liveCostWarn}
      liveThinkingOpen={liveThinkingOpen}
      onToggleLiveThinking={toggleLiveThinking}
      showTaskBoardInCurrent={showTaskBoardInCurrent}
      approvingRunId={approvingRunId}
      rejectingRunId={rejectingRunId}
      onApproveRun={onApproveRun}
      onRejectRun={onRejectRun}
      nodesById={nodesById}
      nodesByTitle={nodesByTitle}
      onFocusNode={onFocusNode}
      onPreviewNode={onPreviewNode}
      onSendPrompt={onSendPrompt}
      onOpenSettings={onOpenSettings}
      visibleQueuedSteers={visibleQueuedSteers}
      busySteerId={busySteerId}
      onRecallSteer={onRecallSteer}
      onRemoveSteer={onRemoveSteer}
      readOnly={readOnly}
      renderLiveClientActions={renderLiveClientActions}
    />
  );
});

interface DrawerComposerProps {
  activeCanvasId: string;
  activeFolderId: string | null;
  activeFolderName: string | null;
  activeFolderCanEdit: boolean;
  canEditActiveCanvas: boolean;
  activeCanvasOwnerName: string;
  activeCanvasPendingRequestId: string | null;
  activeCanvasTitle: string;
  receptionOpen: boolean;
  currentThreadId: string;
  currentThreadTitle: string;
  isRunBusy: boolean;
  isSubmittingSend: boolean;
  nodesById: Map<string, LumenNode>;
  allMentionableNodes: LumenNode[];
  onFocusNode: (nodeId: string) => void;
  onSendFromComposer: (rawText: string) => Promise<boolean>;
  onStopActiveRun: () => void;
  composerBridgeRef: MutableRefObject<DrawerComposerBridge | null>;
}

/**
 * Isolated leaf composer owning `composerDraft`, attachments, `@`/`/` menus, `usePromptHistory`,
 * and voice dictation (`FE-A-P0-2`).
 * Stays mounted inside `MainChatDrawer` to preserve `attachedFiles` preview URLs and
 * `uploadPromisesRef`, while gating Zustand draft/selection selectors on `receptionOpen`
 * so typing in `BottomTaskComposer` causes zero hidden-drawer renders or textarea reflows.
 */
const DrawerComposer = memo(function DrawerComposer({
  activeCanvasId,
  activeFolderId,
  activeFolderName,
  activeFolderCanEdit,
  canEditActiveCanvas,
  activeCanvasOwnerName,
  activeCanvasPendingRequestId,
  activeCanvasTitle,
  receptionOpen,
  currentThreadId,
  currentThreadTitle,
  isRunBusy,
  isSubmittingSend,
  nodesById,
  allMentionableNodes,
  onFocusNode,
  onSendFromComposer,
  onStopActiveRun,
  composerBridgeRef,
}: DrawerComposerProps) {
  const openRequestEditModal = useRequestEditModalStore((s) => s.openRequestEditModal);

  const agentModel = usePreferencesStore((s) => s.agentModel);
  const setAgentModel = usePreferencesStore((s) => s.setAgentModel);
  const providerStatus = useRuntimeStore((s) => s.providerStatus);
  const agentThinkingEffort = usePreferencesStore((s) => s.agentThinkingEffort);
  const setAgentThinkingEffort = usePreferencesStore((s) => s.setAgentThinkingEffort);
  const agentWebSearch = usePreferencesStore((s) => s.agentWebSearch);
  const setAgentWebSearch = usePreferencesStore((s) => s.setAgentWebSearch);
  const mediaQualityTier = usePreferencesStore((s) => s.mediaQualityTier);
  const setMediaQualityTier = usePreferencesStore((s) => s.setMediaQualityTier);
  const prefGenMode = usePreferencesStore((s) => s.generationMode);
  const canvasGenMode = useCanvasStore((s) => s.canvasSettings.generation_mode);
  const updateCanvasSettings = useCanvasStore((s) => s.updateCanvasSettings);
  const authUser = useAuthStore((s) => s.user);
  const currentGenMode: GenerationAutonomy = resolveEffectiveGenerationMode(
    canvasGenMode,
    authUser?.preferences?.generation_mode,
    prefGenMode,
  );
  const activeGenModeOpt =
    GENERATION_MODE_OPTIONS.find((o) => o.id === currentGenMode) ?? GENERATION_MODE_OPTIONS[0];

  const handleSelectDrawerGenMode = useCallback(
    async (mode: GenerationAutonomy) => {
      if (mode === currentGenMode) return;
      await switchGenerationMode(mode, {
        syncCanvasFn: updateCanvasSettings,
        prevMode: currentGenMode,
        getFallbackMode: () =>
          resolveEffectiveGenerationMode(
            useCanvasStore.getState().canvasSettings.generation_mode,
            useAuthStore.getState().user?.preferences?.generation_mode,
            DEFAULT_GENERATION_MODE,
          ),
      });
    },
    [currentGenMode, updateCanvasSettings],
  );

  // Measure the actual composer toolbar inner width via ResizeObserver and quantize into
  // progressive per-chip tiers so chips fold one-by-one and consolidate into a single settings
  // capsule at ultra-narrow widths — ALWAYS keeping one clean horizontal row.
  const toolbarRowRef = useRef<HTMLDivElement | null>(null);
  const [measuredToolbarWidth, setMeasuredToolbarWidth] = useState<number>(() =>
    Math.max(240, useRuntimeStore.getState().receptionWidth - 54),
  );
  useEffect(() => {
    const el = toolbarRowRef.current;
    if (!el || typeof ResizeObserver === 'undefined') return;
    const sync = (w: number) => {
      if (w <= 0) return;
      const rounded = Math.round(w);
      setMeasuredToolbarWidth((prev) => (Math.abs(prev - rounded) >= 2 ? rounded : prev));
    };
    sync(el.getBoundingClientRect().width);
    const ro = new ResizeObserver((entries) => {
      const entry = entries[0];
      if (entry) sync(entry.contentRect.width);
    });
    ro.observe(el);
    return () => ro.disconnect();
  }, [canEditActiveCanvas, receptionOpen]);

  const effectiveToolbarWidth = measuredToolbarWidth - (isRunBusy ? 34 : 0);
  const isCollapsedToSettingsPill = effectiveToolbarWidth < 332;
  const isUltraNarrowCollapsed = isCollapsedToSettingsPill && effectiveToolbarWidth < 236;
  const showCompactSettingsLabel = effectiveToolbarWidth >= 274;
  const showWebSearchLabel = !isCollapsedToSettingsPill && effectiveToolbarWidth >= 542;
  const mediaTierLabelMode: 'full' | 'short' | 'icon' = isCollapsedToSettingsPill
    ? 'icon'
    : effectiveToolbarWidth >= 508
      ? 'full'
      : effectiveToolbarWidth >= 402
        ? 'short'
        : 'icon';
  const thinkingLabelMode: 'full' | 'short' | 'icon' = isCollapsedToSettingsPill
    ? 'icon'
    : effectiveToolbarWidth >= 472
      ? 'full'
      : effectiveToolbarWidth >= 436
        ? 'short'
        : 'icon';
  const isCompactGenMode = !isCollapsedToSettingsPill && effectiveToolbarWidth < 368;
  const input = useRuntimeStore((s) => (receptionOpen ? s.composerDraft : ''));
  const setComposerDraft = useRuntimeStore((s) => s.setComposerDraft);
  const composerRefNodeIds = useRuntimeStore((s) =>
    receptionOpen ? s.composerRefNodeIds : EMPTY_STR_ARR,
  );
  const composerMentionLinkedNodeIds = useRuntimeStore((s) =>
    receptionOpen ? s.composerMentionLinkedNodeIds : EMPTY_STR_ARR,
  );
  const composerStyleRefs = useRuntimeStore((s) =>
    receptionOpen ? s.composerStyleRefs : EMPTY_STYLE_REFS,
  );
  const excludedSelectedIds = useRuntimeStore((s) =>
    receptionOpen ? s.excludedSelectedIds : EMPTY_STR_ARR,
  );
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
  const pointAnchor = useRuntimeStore((s) => (receptionOpen ? s.pointAnchor : null));
  const setPointAnchor = useRuntimeStore((s) => s.setPointAnchor);
  const startRefPickSession = useRuntimeStore((s) => s.startRefPickSession);
  const openCharacterModal = useRuntimeStore((s) => s.openCharacterModal);
  const openLibraryDrawer = useRuntimeStore((s) => s.openLibraryDrawer);
  const showToast = useRuntimeStore((s) => s.showToast);
  const memorySavedBanner = useRuntimeStore((s) => (receptionOpen ? s.memorySavedBanner : null));
  const setMemorySavedBanner = useRuntimeStore((s) => s.setMemorySavedBanner);
  const pendingComposerInsertText = useRuntimeStore((s) =>
    receptionOpen ? s.pendingComposerInsertText : null,
  );
  const consumePendingComposerInsert = useRuntimeStore((s) => s.consumePendingComposerInsert);
  const composerExpandTick = useRuntimeStore((s) => (receptionOpen ? s.composerExpandTick : 0));
  const canvasToolMode = useRuntimeStore((s) => (receptionOpen ? s.canvasToolMode : 'select'));
  const setCanvasToolMode = useRuntimeStore((s) => s.setCanvasToolMode);
  const isWaitingApproval = useRuntimeStore((s) =>
    Boolean(
      receptionOpen &&
        currentThreadId &&
        s.activeRunsByThread[currentThreadId]?.status === 'waiting_approval',
    ),
  );

  const selCacheRef = useRef<{ ver: number; sig: string }>({ ver: -1, sig: '' });
  const selectedIdsSig = useCanvasStore(
    useCallback(
      (s) => {
        if (!receptionOpen) return '';
        if (selCacheRef.current.ver === s.graphMetaVersion) {
          return selCacheRef.current.sig;
        }
        let sig = '';
        for (const n of s.nodes) {
          if (!n.hidden && n.selected && (n.type === 'mediaNode' || n.type === 'groupNode')) {
            sig += `${n.id},`;
          }
        }
        selCacheRef.current = { ver: s.graphMetaVersion, sig };
        return sig;
      },
      [receptionOpen],
    ),
  );

  const selectedCanvasIds = useMemo(
    () => (selectedIdsSig ? selectedIdsSig.slice(0, -1).split(',') : EMPTY_STR_ARR),
    [selectedIdsSig],
  );

  useEffect(() => {
    if (!receptionOpen) return;
    pruneExcludedSelectedIds(selectedCanvasIds);
  }, [pruneExcludedSelectedIds, receptionOpen, selectedCanvasIds]);

  const effectiveComposerRefIds = useMemo(
    () =>
      composerRefNodeIds.length > 0
        ? Array.from(new Set(composerRefNodeIds))
        : EMPTY_STR_ARR,
    [composerRefNodeIds],
  );

  const ambientSelectedIds = useMemo(() => {
    if (selectedCanvasIds.length === 0) return EMPTY_STR_ARR;
    const excludedSet = new Set(excludedSelectedIds);
    const explicitSet = new Set(composerRefNodeIds);
    const list = selectedCanvasIds.filter(
      (id) => !excludedSet.has(id) && !explicitSet.has(id),
    );
    return list.length > 0 ? list : EMPTY_STR_ARR;
  }, [composerRefNodeIds, excludedSelectedIds, selectedCanvasIds]);

  const folderCharacterCards = useCanvasStore((s) => s.folderCharacterCards);
  const canvasCharacterCards = useCanvasStore((s) => s.canvasCharacterCards);
  const mergedCharacterCards = useMemo(
    () => mergeActiveCharacterCards(folderCharacterCards, canvasCharacterCards),
    [folderCharacterCards, canvasCharacterCards],
  );

  const setInput = useCallback(
    (next: string | ((prev: string) => string)) => {
      const resolved =
        typeof next === 'function' ? next(useRuntimeStore.getState().composerDraft) : next;
      setComposerDraft(resolved);
    },
    [setComposerDraft],
  );

  const [plusMenuOpen, setPlusMenuOpen] = useState(false);
  const [agentModelMenuOpen, setAgentModelMenuOpen] = useState(false);
  const [agentThinkingMenuOpen, setAgentThinkingMenuOpen] = useState(false);
  const [mediaTierMenuOpen, setMediaTierMenuOpen] = useState(false);
  const [genModeMenuOpen, setGenModeMenuOpen] = useState(false);
  const [compactSettingsOpen, setCompactSettingsOpen] = useState(false);
  const [atMatch, setAtMatch] = useState<AtMentionMatch | null>(null);
  const [atActiveIdx, setAtActiveIdx] = useState(0);
  const [hashMatch, setHashMatch] = useState<HashStyleMatch | null>(null);
  const [slashDismissedForInput, setSlashDismissedForInput] = useState<string | null>(null);
  const [slashActiveIdx, setSlashActiveIdx] = useState(0);
  const [composerCharacterIds, setComposerCharacterIds] = useState<string[]>([]);
  const [attachedFiles, setAttachedFiles] = useState<AttachedComposerFile[]>([]);
  const [awaitingSendUploads, setAwaitingSendUploads] = useState(false);
  const [dragOverInput, setDragOverInput] = useState(false);

  const composerBoxRef = useRef<HTMLDivElement | null>(null);
  const textareaRef = useRef<HTMLTextAreaElement | null>(null);
  const styleMenuRef = useRef<StyleMentionMenuHandle | null>(null);
  const plusMenuRef = useRef<HTMLDivElement | null>(null);
  const agentModelMenuRef = useRef<HTMLDivElement | null>(null);
  const agentThinkingMenuRef = useRef<HTMLDivElement | null>(null);
  const mediaTierMenuRef = useRef<HTMLDivElement | null>(null);
  const compactSettingsBtnRef = useRef<HTMLButtonElement | null>(null);
  const compactSettingsPopoverRef = useRef<HTMLDivElement | null>(null);
  const fileUploadRef = useRef<HTMLInputElement | null>(null);
  const attachedFilesRef = useRef<AttachedComposerFile[]>([]);
  attachedFilesRef.current = attachedFiles;
  const uploadPromisesRef = useRef<Map<string, Promise<UploadedAssetPayload | null>>>(new Map());
  const mentionedNodeIdsRef = useRef<Set<string>>(new Set());
  const unmountedRef = useRef(false);
  const currentThreadIdRef = useRef(currentThreadId);
  currentThreadIdRef.current = currentThreadId;
  const composerCharacterIdsRef = useRef(composerCharacterIds);
  composerCharacterIdsRef.current = composerCharacterIds;
  const effectiveComposerRefIdsRef = useRef(effectiveComposerRefIds);
  effectiveComposerRefIdsRef.current = effectiveComposerRefIds;
  const ambientSelectedIdsRef = useRef(ambientSelectedIds);
  ambientSelectedIdsRef.current = ambientSelectedIds;
  const awaitingSendUploadsRef = useRef(awaitingSendUploads);
  awaitingSendUploadsRef.current = awaitingSendUploads;

  const mentionSourcesRef = useRef({
    nodes: allMentionableNodes,
    characterCards: mergedCharacterCards,
  });
  mentionSourcesRef.current = {
    nodes: allMentionableNodes,
    characterCards: mergedCharacterCards,
  };

  const { dictating, toggleDictation, stopDictation } = useVoiceAsr({
    onTranscript: setInput,
    getCurrentText: () => useRuntimeStore.getState().composerDraft,
    unsupportedMessage: '当前浏览器不支持语音输入，请使用 Chrome / Edge 或直接输入文字',
  });

  const getCurrentThreadMessages = useCallback(() => {
    const tid = currentThreadIdRef.current;
    return tid ? (useRuntimeStore.getState().messagesByThread[tid] ?? []) : [];
  }, []);
  const applyPromptHistoryValue = useCallback(
    (nextText: string) => {
      setInput(nextText);
      setAtMatch(null);
      setHashMatch(null);
      setSlashDismissedForInput(nextText || null);
    },
    [setInput],
  );
  const getDrawerTextarea = useCallback(() => textareaRef.current, []);
  const { handleHistoryKeyDown: handlePromptHistoryKeyDown, resetHistory: resetPromptHistory } =
    usePromptHistory({
      getMessages: getCurrentThreadMessages,
      scopeKey: `${activeCanvasId}:${currentThreadId}`,
      value: input,
      onApplyValue: applyPromptHistoryValue,
      getTextarea: getDrawerTextarea,
    });

  const anyComposerMenuOpen = Boolean(
    plusMenuOpen ||
      agentModelMenuOpen ||
      agentThinkingMenuOpen ||
      mediaTierMenuOpen ||
      genModeMenuOpen ||
      compactSettingsOpen,
  );

  useEscapeLayer(
    receptionOpen && anyComposerMenuOpen,
    () => {
      setPlusMenuOpen(false);
      setAgentModelMenuOpen(false);
      setAgentThinkingMenuOpen(false);
      setMediaTierMenuOpen(false);
      setGenModeMenuOpen(false);
      setCompactSettingsOpen(false);
    },
    LAYERS.INLINE_POPOVER,
  );

  useEffect(() => {
    if (isCollapsedToSettingsPill) {
      setAgentThinkingMenuOpen(false);
      setMediaTierMenuOpen(false);
      setGenModeMenuOpen(false);
    } else {
      setCompactSettingsOpen(false);
    }
  }, [isCollapsedToSettingsPill]);

  useEffect(() => {
    warmStyleMentionCache();
  }, []);

  useEffect(() => {
    if (!receptionOpen) {
      stopDictation();
      resetPromptHistory();
      setPlusMenuOpen(false);
      setAgentModelMenuOpen(false);
      setAgentThinkingMenuOpen(false);
      setMediaTierMenuOpen(false);
      setGenModeMenuOpen(false);
      setCompactSettingsOpen(false);
      setAtMatch(null);
      setHashMatch(null);
    }
  }, [receptionOpen, resetPromptHistory, stopDictation]);

  useEffect(() => {
    unmountedRef.current = false;
    const promisesMap = uploadPromisesRef.current;
    return () => {
      unmountedRef.current = true;
      for (const item of attachedFilesRef.current) {
        if (item.previewUrl) {
          URL.revokeObjectURL(item.previewUrl);
        }
      }
      promisesMap.clear();
    };
  }, []);

  // Guard textarea height reflow: skip when hidden, and only reset height='40px' when shrinking,
  // opening the panel, or newline count changed.
  const prevInputLenRef = useRef(0);
  const prevNewlineCountRef = useRef(0);
  const wasReceptionOpenRef = useRef(receptionOpen);

  useEffect(() => {
    if (!receptionOpen) {
      wasReceptionOpenRef.current = false;
      return;
    }
    const el = textareaRef.current;
    if (!el) return;
    const len = input.length;
    let newlines = 0;
    for (let i = 0; i < len; i += 1) {
      if (input.charCodeAt(i) === 10) newlines += 1;
    }
    const justOpened = !wasReceptionOpenRef.current;
    wasReceptionOpenRef.current = true;
    const shrank = len < prevInputLenRef.current;
    const newlinesChanged = newlines !== prevNewlineCountRef.current;
    prevInputLenRef.current = len;
    prevNewlineCountRef.current = newlines;

    const prevScroll = el.scrollTop;
    if (justOpened || shrank || newlinesChanged) {
      el.style.height = '40px';
    }
    const targetH = Math.min(el.scrollHeight, 140);
    if (el.style.height !== `${targetH}px`) {
      el.style.height = `${targetH}px`;
    }
    el.scrollTop = prevScroll;
  }, [input, receptionOpen]);

  // Close composer menus on outside click
  useEffect(() => {
    if (!anyComposerMenuOpen) return;
    const onDown = (e: PointerEvent) => {
      const tgt = e.target as Node | null;
      if (plusMenuOpen && plusMenuRef.current && tgt && !plusMenuRef.current.contains(tgt)) {
        setPlusMenuOpen(false);
      }
      if (
        agentModelMenuOpen &&
        agentModelMenuRef.current &&
        tgt &&
        !agentModelMenuRef.current.contains(tgt)
      ) {
        setAgentModelMenuOpen(false);
      }
      if (
        agentThinkingMenuOpen &&
        agentThinkingMenuRef.current &&
        tgt &&
        !agentThinkingMenuRef.current.contains(tgt)
      ) {
        setAgentThinkingMenuOpen(false);
      }
      if (
        mediaTierMenuOpen &&
        mediaTierMenuRef.current &&
        tgt &&
        !mediaTierMenuRef.current.contains(tgt)
      ) {
        setMediaTierMenuOpen(false);
      }
      if (
        compactSettingsOpen &&
        tgt &&
        !compactSettingsBtnRef.current?.contains(tgt) &&
        !compactSettingsPopoverRef.current?.contains(tgt)
      ) {
        setCompactSettingsOpen(false);
      }
    };
    window.addEventListener('pointerdown', onDown, true);
    return () => window.removeEventListener('pointerdown', onDown, true);
  }, [
    anyComposerMenuOpen,
    plusMenuOpen,
    agentModelMenuOpen,
    agentThinkingMenuOpen,
    mediaTierMenuOpen,
    compactSettingsOpen,
  ]);

  // Prune composer-picked character IDs whenever the draft drops their @name / @alias mentions
  useEffect(() => {
    if (!receptionOpen) return;
    setComposerCharacterIds((prev) => {
      if (prev.length === 0) return prev;
      if (!input.trim()) return [];
      const cardById = new Map(mergedCharacterCards.map((c) => [c.id, c]));
      const next = prev.filter((cid) => hasCharacterAtMentionInText(input, cardById.get(cid)));
      return next.length === prev.length ? prev : next;
    });
  }, [input, mergedCharacterCards, receptionOpen]);

  // Clear picked character IDs and close inline composer menus when switching canvases
  useEffect(() => {
    setComposerCharacterIds([]);
    setPlusMenuOpen(false);
    setAgentModelMenuOpen(false);
    setAgentThinkingMenuOpen(false);
    setMediaTierMenuOpen(false);
    setGenModeMenuOpen(false);
    setCompactSettingsOpen(false);
  }, [activeCanvasId]);

  useEffect(() => {
    if (!pendingComposerInsertText || !receptionOpen || !canEditActiveCanvas) return;
    const snippet = consumePendingComposerInsert();
    if (!snippet) return;
    setInput((prev) => {
      const cleanPrev = prev.replace(/\s+$/, '');
      return cleanPrev ? `${cleanPrev} ${snippet.trim()} ` : `${snippet.trim()} `;
    });
    requestAnimationFrame(() => {
      const el = textareaRef.current;
      if (el) {
        el.focus();
        const len = el.value.length;
        el.setSelectionRange(len, len);
      }
    });
  }, [
    canEditActiveCanvas,
    consumePendingComposerInsert,
    pendingComposerInsertText,
    receptionOpen,
    setInput,
  ]);

  const mentionCandidates = useMemo(() => {
    if (!receptionOpen || !atMatch) return [];
    return buildAtMentionCandidates(allMentionableNodes, atMatch.query, {
      characterCards: mergedCharacterCards,
    });
  }, [allMentionableNodes, atMatch, mergedCharacterCards, receptionOpen]);

  const handleSelectMentionNode = (item: AtMentionCandidate) => {
    if (!atMatch) return;
    if (item.kind === 'character') {
      const { nextText, nextCaret } = spliceAtMention(input, atMatch, item.card.name || '角色');
      setInput(nextText);
      if (item.card.id) {
        setComposerCharacterIds((prev) =>
          prev.includes(item.card.id) ? prev : [...prev, item.card.id],
        );
      }
      setAtMatch(null);
      setAtActiveIdx(0);
      requestAnimationFrame(() => {
        const el = textareaRef.current;
        if (el) {
          el.focus();
          el.setSelectionRange(nextCaret, nextCaret);
        }
      });
      return;
    }
    const nd = item.node;
    const { nextText, nextCaret } = spliceAtMention(input, atMatch, nd.data.title || '节点');
    setInput(nextText);
    mentionedNodeIdsRef.current.add(nd.id);
    if (!composerRefNodeIds.includes(nd.id)) {
      setComposerRefNodes([...composerRefNodeIds, nd.id]);
    }
    addComposerMentionLinkedNode(nd.id);
    includeSelectedNodeId(nd.id);
    setAtMatch(null);
    setAtActiveIdx(0);
    requestAnimationFrame(() => {
      const el = textareaRef.current;
      if (el) {
        el.focus();
        el.setSelectionRange(nextCaret, nextCaret);
      }
    });
  };

  useEffect(() => {
    if (slashDismissedForInput !== null && slashDismissedForInput !== input) {
      setSlashDismissedForInput(null);
    }
  }, [input, slashDismissedForInput]);

  const isSlashDismissed =
    slashDismissedForInput !== null && slashDismissedForInput === input;

  const slashQuery = useMemo(() => {
    if (!receptionOpen || !canEditActiveCanvas || atMatch || hashMatch || isSlashDismissed) {
      return null;
    }
    return detectSlashCommandQuery(input);
  }, [atMatch, canEditActiveCanvas, hashMatch, input, isSlashDismissed, receptionOpen]);

  const slashCandidates = useMemo(() => filterSlashCommands(slashQuery), [slashQuery]);

  // Dismiss @mention / #style / /slash menu on outside click — track open boolean only so typing never rebinds listener
  const isMentionOrSlashOpen =
    receptionOpen && (Boolean(atMatch) || Boolean(hashMatch) || slashCandidates.length > 0);
  const hasSlashMenuRef = useRef(false);
  hasSlashMenuRef.current = slashCandidates.length > 0;

  useEffect(() => {
    if (!isMentionOrSlashOpen) return;
    const onDown = (e: PointerEvent) => {
      const tgt = e.target as Node | null;
      if (composerBoxRef.current && tgt && !composerBoxRef.current.contains(tgt)) {
        setAtMatch(null);
        setHashMatch(null);
        if (hasSlashMenuRef.current) {
          setSlashDismissedForInput(useRuntimeStore.getState().composerDraft);
        }
      }
    };
    window.addEventListener('pointerdown', onDown, true);
    return () => window.removeEventListener('pointerdown', onDown, true);
  }, [isMentionOrSlashOpen]);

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
        setInput(nextText);
        setHashMatch(null);
        requestAnimationFrame(() => {
          const el = textareaRef.current;
          if (el) {
            el.focus();
            el.setSelectionRange(nextCaret, nextCaret);
          }
        });
      } else {
        setHashMatch(null);
      }
    },
    [hashMatch, setInput, showToast],
  );

  const handleSelectSlashCommand = (item: SlashCommandItem) => {
    setSlashDismissedForInput(null);
    setSlashActiveIdx(0);
    setAtMatch(null);
    setHashMatch(null);
    applySlashDirectorCommand(item, {
      setText: setInput,
      focusInput: () => {
        const el = textareaRef.current;
        if (el) {
          el.focus();
          const len = el.value.length;
          el.setSelectionRange(len, len);
        }
      },
      onCloseComposerIfTool: () => {
        setPlusMenuOpen(false);
        setAgentModelMenuOpen(false);
        setAgentThinkingMenuOpen(false);
        setMediaTierMenuOpen(false);
        setGenModeMenuOpen(false);
        setCompactSettingsOpen(false);
      },
    });
  };

  // Bi-directional sync: if user backspaces `@Title` in drawer (including chips linked before Ctrl+J), remove auto-linked ref chip
  useEffect(() => {
    if (!receptionOpen) return;
    const curLinkedIds = Array.from(
      new Set([
        ...useRuntimeStore.getState().composerMentionLinkedNodeIds,
        ...mentionedNodeIdsRef.current,
      ]),
    );
    if (curLinkedIds.length === 0) return;
    const idsByTitle = new Map<string, string[]>();
    for (const nid of curLinkedIds) {
      const rawTitle = nodesById.get(nid)?.data.title ?? '';
      const clean = rawTitle.replace(/^@+/, '').trim();
      if (!clean) continue;
      const arr = idsByTitle.get(clean) ?? [];
      arr.push(nid);
      idsByTitle.set(clean, arr);
    }
    const curRefs = useRuntimeStore.getState().composerRefNodeIds;
    for (const [cleanTitle, linkedIds] of idsByTitle.entries()) {
      const remainingOccurrences = countMentionOccurrences(input, cleanTitle);
      while (linkedIds.length > remainingOccurrences) {
        const removedId = linkedIds.pop();
        if (!removedId) break;
        mentionedNodeIdsRef.current.delete(removedId);
        removeComposerMentionLinkedNode(removedId);
        if (curRefs.includes(removedId)) {
          removeComposerRefNode(removedId);
        }
      }
    }
  }, [
    composerMentionLinkedNodeIds,
    input,
    nodesById,
    receptionOpen,
    removeComposerMentionLinkedNode,
    removeComposerRefNode,
  ]);

  const handleRemoveDrawerRefChip = useCallback(
    (rid: string) => {
      mentionedNodeIdsRef.current.delete(rid);
      removeComposerMentionLinkedNode(rid);
      const nd = nodesById.get(rid);
      const nodeTitle = nd?.data.title?.trim();
      if (nodeTitle) {
        setInput((prev) => stripSingleMentionTokenFromText(prev, nodeTitle));
      }
      if (useRuntimeStore.getState().composerRefNodeIds.includes(rid)) {
        removeComposerRefNode(rid);
      }
      if (selectedCanvasIds.includes(rid)) {
        excludeSelectedNodeId(rid);
      }
    },
    [
      excludeSelectedNodeId,
      nodesById,
      removeComposerMentionLinkedNode,
      removeComposerRefNode,
      selectedCanvasIds,
      setInput,
    ],
  );

  const handlePromoteAmbientToRefs = useCallback(() => {
    if (ambientSelectedIds.length === 0) return;
    setComposerRefNodes(Array.from(new Set([...composerRefNodeIds, ...ambientSelectedIds])));
  }, [ambientSelectedIds, composerRefNodeIds, setComposerRefNodes]);

  const handleDismissAmbientSelection = useCallback(() => {
    if (ambientSelectedIds.length === 0) return;
    for (const id of ambientSelectedIds) {
      excludeSelectedNodeId(id);
    }
    useCanvasStore.getState().onNodesChange(
      ambientSelectedIds.map((id) => ({ id, type: 'select' as const, selected: false })),
    );
  }, [ambientSelectedIds, excludeSelectedNodeId]);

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

  const hasComposerClearable =
    input.length > 0 ||
    attachedFiles.length > 0 ||
    effectiveComposerRefIds.length > 0 ||
    composerStyleRefs.length > 0 ||
    composerCharacterIds.length > 0 ||
    Boolean(pointAnchor);

  const handleClearComposer = useCallback(() => {
    stopDictation({ discardPending: true });
    resetPromptHistory();
    setInput('');
    uploadPromisesRef.current.clear();
    if (attachedFilesRef.current.length > 0) {
      for (const item of attachedFilesRef.current) {
        if (item.previewUrl) {
          URL.revokeObjectURL(item.previewUrl);
        }
      }
      attachedFilesRef.current = [];
      setAttachedFiles([]);
    }
    clearComposerRefNodes();
    clearComposerStyleRefs();
    selectedCanvasIds.forEach(excludeSelectedNodeId);
    setComposerCharacterIds([]);
    mentionedNodeIdsRef.current.clear();
    setPointAnchor(null);
    setAtMatch(null);
    setHashMatch(null);
    setSlashDismissedForInput(null);
    requestAnimationFrame(() => {
      textareaRef.current?.focus();
    });
  }, [
    clearComposerRefNodes,
    clearComposerStyleRefs,
    excludeSelectedNodeId,
    resetPromptHistory,
    selectedCanvasIds,
    setInput,
    setPointAnchor,
    stopDictation,
  ]);

  const startSingleFileUpload = useCallback(
    (itemId: string, file: File): Promise<UploadedAssetPayload | null> => {
      const existing = uploadPromisesRef.current.get(itemId);
      if (existing) return existing;

      setAttachedFiles((prev) =>
        prev.map((f) =>
          f.id === itemId ? { ...f, status: 'uploading', error: undefined } : f,
        ),
      );

      const originCanvasId = useCanvasStore.getState().activeCanvasId;
      const p = uploadAssetApi(file, resolveActiveCanvasUploadSpace())
        .then((uploaded): UploadedAssetPayload => {
          if (
            !unmountedRef.current &&
            useCanvasStore.getState().activeCanvasId === originCanvasId
          ) {
            setAttachedFiles((prev) =>
              prev.map((f) =>
                f.id === itemId
                  ? {
                      ...f,
                      status: 'done',
                      uploadedAsset: uploaded,
                      error: undefined,
                    }
                  : f,
              ),
            );
          }
          return uploaded;
        })
        .catch((err): null => {
          const errMsg = err instanceof Error ? err.message : '上传素材失败';
          if (
            !unmountedRef.current &&
            useCanvasStore.getState().activeCanvasId === originCanvasId
          ) {
            setAttachedFiles((prev) =>
              prev.map((f) =>
                f.id === itemId ? { ...f, status: 'error', error: errMsg } : f,
              ),
            );
          }
          return null;
        })
        .finally(() => {
          uploadPromisesRef.current.delete(itemId);
        });

      uploadPromisesRef.current.set(itemId, p);
      return p;
    },
    [],
  );

  const prevCanvasIdRef = useRef(activeCanvasId);
  useEffect(() => {
    if (prevCanvasIdRef.current === activeCanvasId) return;
    const hadPrevCanvas = Boolean(prevCanvasIdRef.current);
    prevCanvasIdRef.current = activeCanvasId;

    if (!hadPrevCanvas && activeCanvasId) {
      for (const item of attachedFilesRef.current) {
        if (
          item.status === 'uploading' &&
          !item.uploadedAsset &&
          !uploadPromisesRef.current.has(item.id)
        ) {
          void startSingleFileUpload(item.id, item.file);
        }
      }
      return;
    }

    uploadPromisesRef.current.clear();
    if (attachedFilesRef.current.length > 0) {
      for (const item of attachedFilesRef.current) {
        if (item.previewUrl) {
          URL.revokeObjectURL(item.previewUrl);
        }
      }
      attachedFilesRef.current = [];
      setAttachedFiles([]);
    }
  }, [activeCanvasId, startSingleFileUpload]);

  useEffect(() => {
    if (!canEditActiveCanvas) {
      stopDictation({ discardPending: true });
      clearComposerStyleRefs();
      setPlusMenuOpen(false);
      setAgentModelMenuOpen(false);
      setAgentThinkingMenuOpen(false);
      setMediaTierMenuOpen(false);
      setGenModeMenuOpen(false);
      setCompactSettingsOpen(false);
      setAtMatch(null);
      setHashMatch(null);
      uploadPromisesRef.current.clear();
      if (attachedFilesRef.current.length > 0) {
        for (const item of attachedFilesRef.current) {
          if (item.previewUrl) {
            URL.revokeObjectURL(item.previewUrl);
          }
        }
        attachedFilesRef.current = [];
        setAttachedFiles([]);
      }
    }
  }, [canEditActiveCanvas, clearComposerStyleRefs, stopDictation]);

  useEffect(() => {
    if (!canEditActiveCanvas) return;
    if (receptionOpen && (composerExpandTick > 0 || currentThreadId)) {
      requestAnimationFrame(() => {
        const el = textareaRef.current;
        if (el) {
          const m = detectAtMentionAtCursor(el.value, el.selectionStart, mentionSourcesRef.current);
          setAtMatch(m);
          setHashMatch(m ? null : detectHashStyleAtCursor(el.value, el.selectionStart));
        }
        const activeEl = document.activeElement;
        if (
          activeEl instanceof HTMLInputElement ||
          (activeEl instanceof HTMLTextAreaElement && activeEl !== el)
        ) {
          return;
        }
        el?.focus();
      });
    }
  }, [canEditActiveCanvas, receptionOpen, composerExpandTick, currentThreadId]);

  const handleAddFiles = (files: File[]) => {
    if (!useCanvasStore.getState().canEditActiveCanvas) {
      showToast('当前画布为只读浏览模式', 'warning');
      return;
    }
    if (files.length === 0) return;
    setPlusMenuOpen(false);
    const newItems: AttachedComposerFile[] = [];
    for (const file of files) {
      const check = validateMediaUploadFile(file);
      if (!check.ok) {
        useRuntimeStore
          .getState()
          .setComposerBanner({ kind: 'error', text: check.error || '文件校验未通过' });
        continue;
      }
      const id = `att_${Date.now()}_${Math.random().toString(36).slice(2, 8)}`;
      const previewUrl = URL.createObjectURL(file);
      newItems.push({
        id,
        file,
        modality: check.modality,
        previewUrl,
        status: 'uploading',
      });
    }
    if (newItems.length === 0) return;

    attachedFilesRef.current = [...attachedFilesRef.current, ...newItems];
    setAttachedFiles((prev) => [...prev, ...newItems]);
    if (activeCanvasId) {
      for (const item of newItems) {
        void startSingleFileUpload(item.id, item.file);
      }
    }
  };

  const handleRetryAttachedFile = useCallback(
    (fileId: string) => {
      if (!useCanvasStore.getState().canEditActiveCanvas) {
        showToast('当前画布为只读浏览模式', 'warning');
        return;
      }
      const target = attachedFilesRef.current.find((f) => f.id === fileId);
      if (!target || !activeCanvasId) return;
      void startSingleFileUpload(target.id, target.file);
    },
    [activeCanvasId, showToast, startSingleFileUpload],
  );

  const handleRemoveAttachedFile = useCallback((fileId: string) => {
    uploadPromisesRef.current.delete(fileId);
    const target = attachedFilesRef.current.find((f) => f.id === fileId);
    if (target?.previewUrl) {
      URL.revokeObjectURL(target.previewUrl);
    }
    attachedFilesRef.current = attachedFilesRef.current.filter((f) => f.id !== fileId);
    setAttachedFiles((prev) => prev.filter((f) => f.id !== fileId));
  }, []);

  const handleClearPointAnchor = useCallback(() => {
    setPointAnchor(null);
  }, [setPointAnchor]);

  composerBridgeRef.current = {
    getAttachedFiles: () => attachedFilesRef.current,
    getComposerCharacterIds: () => composerCharacterIdsRef.current,
    addComposerCharacterIds: (ids: string[]) => {
      const clean = ids.map((id) => (id || '').trim()).filter(Boolean);
      if (clean.length === 0) return;
      setComposerCharacterIds((prev) => {
        const next = Array.from(new Set([...prev, ...clean]));
        composerCharacterIdsRef.current = next;
        return next;
      });
    },
    getEffectiveRefIds: () => effectiveComposerRefIdsRef.current,
    getAmbientSelectedIds: () => ambientSelectedIdsRef.current,
    getAwaitingSendUploads: () => awaitingSendUploadsRef.current,
    setAwaitingSendUploads,
    startSingleFileUpload,
    consumeUploadedFiles: (sentIds) => {
      for (const f of attachedFilesRef.current) {
        if (sentIds.has(f.id) && f.previewUrl) {
          URL.revokeObjectURL(f.previewUrl);
        }
      }
      attachedFilesRef.current = attachedFilesRef.current.filter((f) => !sentIds.has(f.id));
      setAttachedFiles((prev) => prev.filter((f) => !sentIds.has(f.id)));
    },
    resetAfterComposerSend: () => {
      resetPromptHistory();
      setInput('');
      setAtMatch(null);
      setHashMatch(null);
      setPointAnchor(null);
      clearExcludedSelectedIds();
      setComposerCharacterIds([]);
      mentionedNodeIdsRef.current.clear();
      clearComposerRefNodes();
      clearComposerStyleRefs();
      setCompactSettingsOpen(false);
    },
    stopDictation,
    setInputDraft: (text: string) => {
      resetPromptHistory();
      setInput(text);
    },
    focusTextarea: () => {
      requestAnimationFrame(() => {
        const el = textareaRef.current;
        if (el) {
          el.focus();
          const len = el.value.length;
          el.setSelectionRange(len, len);
        }
      });
    },
  };

  const activeAgentModelOpt =
    AGENT_MODEL_OPTIONS.find((m) => m.id === agentModel) ?? AGENT_MODEL_OPTIONS[0];
  const activeThinkingOpt =
    AGENT_THINKING_OPTIONS.find((o) => o.id === agentThinkingEffort) ?? AGENT_THINKING_OPTIONS[0];
  const activeMediaTierOpt =
    MEDIA_QUALITY_TIER_OPTIONS.find((o) => o.id === mediaQualityTier) ??
    MEDIA_QUALITY_TIER_OPTIONS[0];

  const handleSelectDrawerMediaTier = useCallback(
    (tier: MediaQualityTier) => {
      setMediaQualityTier(tier);
      setMediaTierMenuOpen(false);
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

  const canSendComposer =
    !awaitingSendUploads &&
    !isSubmittingSend &&
    (Boolean(input.trim()) || attachedFiles.some((f) => f.status !== 'error'));

  return (
    <div className="shrink-0 px-3 pt-2.5 pb-3">
      <input
        ref={fileUploadRef}
        type="file"
        multiple
        accept="image/*,video/*,audio/*"
        className="hidden"
        onChange={(e) => {
          const picked = Array.from(e.target.files ?? []);
          if (picked.length > 0) {
            handleAddFiles(picked);
          }
          e.target.value = '';
        }}
      />

      {receptionOpen && memorySavedBanner && (
        <div className="lumen-anim-pill-float mb-2 flex items-center justify-between gap-2 rounded-[8px] border border-accent/25 bg-accent-soft px-3 py-1.5 text-[12px] text-fg">
          <div className="flex min-w-0 items-center gap-1.5">
            <Brain className="h-3.5 w-3.5 shrink-0 text-accent" strokeWidth={1.75} />
            <span className="shrink-0 font-medium text-accent">
              {getMemoryScopeBannerLabel(memorySavedBanner.scope)}：
            </span>
            <span className="truncate text-fg">{memorySavedBanner.memory.text}</span>
          </div>
          <div className="flex shrink-0 items-center gap-2">
            {(memorySavedBanner.scope === 'user' ||
              (canEditActiveCanvas &&
                (memorySavedBanner.scope !== 'project' || activeFolderCanEdit))) && (
              <button
                type="button"
                onClick={() => void undoSavedMemory(memorySavedBanner)}
                className="font-medium text-fg hover:underline cursor-pointer"
              >
                撤销
              </button>
            )}
            <button
              type="button"
              title="关闭"
              onClick={() => setMemorySavedBanner(null)}
              className="text-fg-muted hover:text-fg cursor-pointer"
            >
              <X className="h-3 w-3" strokeWidth={1.75} />
            </button>
          </div>
        </div>
      )}

      {!canEditActiveCanvas ? (
        <div className="flex flex-wrap items-center justify-between gap-2 rounded-[12px] border border-warn/30 bg-panel px-3.5 py-2.5 text-[12px] text-fg shadow-lm-sm">
          <div className="flex items-center gap-2">
            <Lock className="h-3.5 w-3.5 shrink-0 text-warn" strokeWidth={1.75} />
            <span className="font-medium text-fg-muted">当前为只读浏览模式</span>
          </div>
          {activeCanvasPendingRequestId ? (
            <span className="inline-flex items-center gap-1 rounded-[6px] border border-warn/25 bg-warn/12 px-2.5 py-1 text-[11px] font-medium text-warn">
              等待作者审批中…
            </span>
          ) : (
            <Button
              variant="primary"
              size="sm"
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
        <div
          ref={composerBoxRef}
          onDragOver={(e) => {
            e.preventDefault();
            setDragOverInput(true);
          }}
          onDragLeave={() => setDragOverInput(false)}
          onDrop={(e) => {
            setDragOverInput(false);
            const dropped = Array.from(e.dataTransfer?.files ?? []).filter(
              (f) =>
                f.type.startsWith('image/') ||
                f.type.startsWith('video/') ||
                f.type.startsWith('audio/'),
            );
            if (dropped.length > 0) {
              e.preventDefault();
              e.stopPropagation();
              handleAddFiles(dropped);
            }
          }}
          className={`relative flex flex-col gap-2 rounded-[20px] border bg-panel px-3.5 pt-3 pb-2.5 shadow-lm-sm transition-[border-color,box-shadow] duration-150 focus-within:border-accent/55 focus-within:ring-3 focus-within:ring-accent-ring ${
            dragOverInput
              ? 'border-accent bg-accent-soft/40 ring-3 ring-accent-ring'
              : 'border-line-strong/85'
          }`}
        >
          {receptionOpen && atMatch && mentionCandidates.length > 0 ? (
            <AtMentionMenu
              candidates={mentionCandidates}
              query={atMatch.query}
              activeIndex={atActiveIdx}
              onSelect={handleSelectMentionNode}
              onHoverIndex={setAtActiveIdx}
              onDismiss={() => setAtMatch(null)}
              className="absolute bottom-full left-0 mb-2 max-w-full"
            />
          ) : receptionOpen && hashMatch ? (
            <StyleMentionMenu
              ref={styleMenuRef}
              open
              query={hashMatch.query}
              selectedStyleIds={composerStyleRefs.map((r) => r.style_id)}
              onSelect={handleSelectHashStyle}
              onDismiss={() => setHashMatch(null)}
              className="absolute bottom-full left-0 mb-2 max-w-full"
            />
          ) : receptionOpen && slashCandidates.length > 0 ? (
            <SlashCommandMenu
              commands={slashCandidates}
              activeIndex={slashActiveIdx}
              onSelect={handleSelectSlashCommand}
              onHoverIndex={setSlashActiveIdx}
              onDismiss={() => setSlashDismissedForInput(input)}
              className="absolute bottom-full left-0 mb-2 max-w-full"
            />
          ) : null}

          {ambientSelectedIds.length > 0 && (
            <div className="pointer-events-none absolute -top-2.5 right-9 left-3.5 z-10 flex items-center">
              <div className="pointer-events-auto inline-flex h-5 max-w-full items-center gap-1 rounded-full border border-line-strong bg-elevated px-2 text-[11px] text-fg-muted shadow-2xs">
                <button
                  type="button"
                  title="定位到当前画布已选节点（可直接用「这个画面」指代）"
                  onClick={() => onFocusNode(ambientSelectedIds[0])}
                  className="inline-flex min-w-0 items-center gap-1 hover:text-fg cursor-pointer"
                >
                  <span className="h-1.5 w-1.5 shrink-0 rounded-full bg-accent" />
                  <span className="max-w-[185px] truncate">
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
                  className="inline-flex h-3.5 w-3.5 shrink-0 items-center justify-center rounded-full text-fg-faint transition-colors hover:bg-control hover:text-fg cursor-pointer"
                >
                  <X className="h-2.5 w-2.5" strokeWidth={2} />
                </button>
              </div>
            </div>
          )}

          {hasComposerClearable && (
            <div className="absolute top-2.5 right-2.5 z-10">
              <Tooltip label="清空输入">
                <button
                  type="button"
                  disabled={awaitingSendUploads || isSubmittingSend}
                  onClick={handleClearComposer}
                  aria-label="清空输入"
                  className="flex h-6 w-6 items-center justify-center rounded-full text-fg-faint transition-colors hover:bg-control hover:text-fg disabled:pointer-events-none disabled:opacity-45 cursor-pointer"
                >
                  <X className="h-3.5 w-3.5" strokeWidth={2} />
                </button>
              </Tooltip>
            </div>
          )}

          <ComposerAttachmentStrip
            effectiveRefIds={effectiveComposerRefIds}
            selectedCanvasIds={selectedCanvasIds}
            composerRefNodeIds={composerRefNodeIds}
            nodesById={nodesById}
            attachedFiles={attachedFiles}
            styleRefs={composerStyleRefs}
            pointAnchor={pointAnchor}
            disabled={awaitingSendUploads || isSubmittingSend}
            onFocusNode={onFocusNode}
            onRemoveRefChip={handleRemoveDrawerRefChip}
            onRemoveStyleRef={removeComposerStyleRef}
            onRetryFile={handleRetryAttachedFile}
            onRemoveFile={handleRemoveAttachedFile}
            onClearPointAnchor={handleClearPointAnchor}
            className={hasComposerClearable ? 'pr-7' : undefined}
          />

          <textarea
            ref={textareaRef}
            data-reception-input="true"
            value={input}
            onPaste={(e) => {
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
                handleAddFiles(mediaFiles);
              }
            }}
            onChange={(e) => {
              const v = e.target.value;
              resetPromptHistory();
              setInput(v);
              setSlashDismissedForInput(null);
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
                  setSlashDismissedForInput(input);
                  return;
                }
              }

              if (e.defaultPrevented) return;
              if (handlePromptHistoryKeyDown(e)) return;
              if (e.key === 'Enter' && !e.shiftKey) {
                e.preventDefault();
                void onSendFromComposer(input);
              }
            }}
            rows={2}
            placeholder={
              isWaitingApproval
                ? '待确认生成中，直接发消息可取消上版并按新指令调整...'
                : isRunBusy
                  ? '运行中，可输入插话补充指令...'
                  : '继续描述，输入 / 调用技能，@ 引用节点，# 挂载风格'
            }
            className={`min-h-[40px] max-h-[140px] w-full resize-none bg-transparent text-[13px] leading-relaxed text-fg placeholder:text-fg-faint outline-none ${
              hasComposerClearable ? 'pr-7' : ''
            }`}
          />

          <div
            ref={toolbarRowRef}
            className="relative flex items-center justify-between gap-1.5 pt-0.5"
          >
            {/* Ultra-Narrow Consolidated Settings Popover (flush with composer width) */}
            {isCollapsedToSettingsPill && compactSettingsOpen && (
              <div
                ref={compactSettingsPopoverRef}
                style={{ zIndex: LAYERS.INLINE_POPOVER }}
                className="lumen-anim-popover-up-left absolute bottom-full left-0 right-0 mb-2 rounded-[14px] border border-line-strong bg-elevated p-2.5 text-[12px] text-fg shadow-lm-lg"
              >
                {/* 1. Generation Confirmation Mode */}
                <div>
                  <div className="mb-1.5 flex items-center justify-between text-[11px] font-medium text-fg-faint">
                    <span>媒体生成确认</span>
                    <span className={currentGenMode === 'auto' ? 'text-warn' : 'text-fg-muted'}>
                      {activeGenModeOpt.label}
                    </span>
                  </div>
                  <div className="grid grid-cols-3 gap-1 rounded-[9px] bg-control/80 p-0.5">
                    {GENERATION_MODE_OPTIONS.map((opt) => {
                      const isSelected = opt.id === currentGenMode;
                      return (
                        <button
                          key={opt.id}
                          type="button"
                          title={opt.desc}
                          onClick={() => void handleSelectDrawerGenMode(opt.id)}
                          className={`inline-flex h-7 items-center justify-center gap-1 rounded-[7px] text-[11px] font-medium transition-colors cursor-pointer ${
                            isSelected
                              ? opt.id === 'auto'
                                ? 'bg-warn/15 text-warn shadow-2xs font-semibold'
                                : 'bg-panel text-fg shadow-2xs font-semibold'
                              : 'text-fg-muted hover:text-fg'
                          }`}
                        >
                          {opt.id === 'manual' ? (
                            <Hand className="h-3 w-3 shrink-0" strokeWidth={1.75} />
                          ) : opt.id === 'auto' ? (
                            <FastForward className="h-3 w-3 shrink-0" strokeWidth={1.75} />
                          ) : (
                            <ShieldCheck
                              className={`h-3 w-3 shrink-0 ${isSelected ? 'text-accent' : ''}`}
                              strokeWidth={1.75}
                            />
                          )}
                          <span>{opt.shortLabel}</span>
                        </button>
                      );
                    })}
                  </div>
                </div>

                {/* 2. Media Quality Tier */}
                <div className="mt-2.5">
                  <div className="mb-1.5 flex items-center justify-between text-[11px] font-medium text-fg-faint">
                    <span>默认出片档位</span>
                    <span className="text-fg-muted">{activeMediaTierOpt.label}</span>
                  </div>
                  <div className="grid grid-cols-3 gap-1 rounded-[9px] bg-control/80 p-0.5">
                    {MEDIA_QUALITY_TIER_OPTIONS.map((opt) => {
                      const isSelected = opt.id === mediaQualityTier;
                      return (
                        <button
                          key={opt.id}
                          type="button"
                          title={opt.desc}
                          onClick={() => handleSelectDrawerMediaTier(opt.id)}
                          className={`inline-flex h-7 items-center justify-center gap-1 rounded-[7px] text-[11px] font-medium transition-colors cursor-pointer ${
                            isSelected
                              ? opt.id === 'economy'
                                ? 'bg-ok/15 text-ok shadow-2xs font-semibold'
                                : 'bg-panel text-fg shadow-2xs font-semibold'
                              : 'text-fg-muted hover:text-fg'
                          }`}
                        >
                          {opt.id === 'economy' ? (
                            <Zap className="h-3 w-3 shrink-0" strokeWidth={1.75} />
                          ) : opt.id === 'quality' ? (
                            <Gem className="h-3 w-3 shrink-0" strokeWidth={1.75} />
                          ) : (
                            <Layers
                              className={`h-3 w-3 shrink-0 ${isSelected ? 'text-accent' : ''}`}
                              strokeWidth={1.75}
                            />
                          )}
                          <span>{opt.shortLabel}</span>
                        </button>
                      );
                    })}
                  </div>
                </div>

                {/* 3. Thinking Intensity */}
                <div className="mt-2.5">
                  <div className="mb-1.5 flex items-center justify-between text-[11px] font-medium text-fg-faint">
                    <span>思考强度</span>
                    <span className="text-fg-muted">{activeThinkingOpt.label}</span>
                  </div>
                  <div className="grid grid-cols-5 gap-1 rounded-[9px] bg-control/80 p-0.5">
                    {AGENT_THINKING_OPTIONS.map((opt) => {
                      const isSelected = opt.id === agentThinkingEffort;
                      return (
                        <button
                          key={opt.id}
                          type="button"
                          title={opt.desc}
                          onClick={() => setAgentThinkingEffort(opt.id)}
                          className={`inline-flex h-7 items-center justify-center rounded-[7px] text-[11px] font-medium transition-colors cursor-pointer ${
                            isSelected
                              ? 'bg-panel text-fg shadow-2xs font-semibold'
                              : 'text-fg-muted hover:text-fg'
                          }`}
                        >
                          {opt.shortLabel}
                        </button>
                      );
                    })}
                  </div>
                </div>

                {/* 4. Web Search Toggle */}
                <div className="mt-2.5 border-t border-line pt-2">
                  <button
                    type="button"
                    role="switch"
                    aria-checked={agentWebSearch}
                    onClick={() => setAgentWebSearch(!agentWebSearch)}
                    className="flex w-full items-center justify-between gap-2 rounded-[8px] px-1 py-1 text-left transition-colors hover:bg-hover cursor-pointer"
                  >
                    <span className="inline-flex items-center gap-1.5 text-[12px] font-medium text-fg">
                      <Globe
                        className={`h-3.5 w-3.5 shrink-0 ${agentWebSearch ? 'text-accent' : 'text-fg-muted'}`}
                        strokeWidth={1.75}
                      />
                      <span>实时联网搜索</span>
                    </span>
                    <span
                      className={`inline-flex h-[18px] w-8 items-center rounded-full p-0.5 transition-colors ${
                        agentWebSearch ? 'bg-accent' : 'bg-line-strong'
                      }`}
                    >
                      <span
                        className={`h-3.5 w-3.5 rounded-full bg-white shadow-2xs transition-transform ${
                          agentWebSearch ? 'translate-x-3.5' : 'translate-x-0'
                        }`}
                      />
                    </span>
                  </button>
                </div>
              </div>
            )}

            <div
              className={`flex min-w-0 items-center ${isUltraNarrowCollapsed ? 'gap-0.5' : 'gap-1'}`}
            >
              {/* '+' Reference & Character Menu */}
              <div ref={plusMenuRef} className="relative shrink-0">
                {plusMenuOpen && (
                  <div
                    style={{ zIndex: LAYERS.INLINE_POPOVER }}
                    className="lumen-anim-popover-up-left absolute bottom-full left-0 mb-2 w-60 rounded-[12px] border border-line-strong bg-elevated p-1 text-[12px] text-fg shadow-lm-lg"
                  >
                    <button
                      type="button"
                      onClick={() => {
                        setPlusMenuOpen(false);
                        startRefPickSession({
                          targetNodeId: '__reception__',
                          targetTitle: currentThreadTitle || '当前会话',
                          allowedModalities: ['text', 'image', 'video', 'audio'],
                          initialSelectedIds: composerRefNodeIds,
                          onConfirmIds: (ids) => setComposerRefNodes(ids),
                        });
                      }}
                      className="flex w-full items-center gap-2.5 rounded-[8px] px-2.5 py-2 text-left font-medium transition-colors hover:bg-control cursor-pointer"
                    >
                      <SquareDashedMousePointer
                        className="h-4 w-4 shrink-0 text-fg-muted"
                        strokeWidth={1.75}
                      />
                      <span>在画布选择参考节点</span>
                    </button>
                    <button
                      type="button"
                      onClick={() => fileUploadRef.current?.click()}
                      className="flex w-full items-center gap-2.5 rounded-[8px] px-2.5 py-2 text-left font-medium transition-colors hover:bg-control cursor-pointer"
                    >
                      <Upload className="h-4 w-4 shrink-0 text-fg-muted" strokeWidth={1.75} />
                      <span>上传本地图片/音视频</span>
                    </button>
                    <div className="my-1 border-t border-line" />
                    <button
                      type="button"
                      onClick={() => {
                        setPlusMenuOpen(false);
                        openCharacterModal(true);
                      }}
                      className="flex w-full items-center justify-between gap-2 rounded-[8px] px-2.5 py-2 text-left font-medium transition-colors hover:bg-control cursor-pointer"
                    >
                      <span className="inline-flex items-center gap-2.5">
                        <UserRound
                          className="h-4 w-4 shrink-0 text-fg-muted"
                          strokeWidth={1.75}
                        />
                        <span>角色资产卡 (@角色)</span>
                      </span>
                      {mergedCharacterCards.length > 0 && (
                        <span className="rounded-[5px] border border-line bg-control px-1.5 py-0.5 font-mono text-[11px] leading-none text-fg-muted tabular-nums">
                          {mergedCharacterCards.length}
                        </span>
                      )}
                    </button>
                    <button
                      type="button"
                      onClick={() => {
                        setPlusMenuOpen(false);
                        openLibraryDrawer(true, 'styles');
                      }}
                      className="flex w-full items-center justify-between gap-2 rounded-[8px] px-2.5 py-2 text-left font-medium transition-colors hover:bg-control cursor-pointer"
                    >
                      <span className="inline-flex items-center gap-2.5">
                        <Palette
                          className="h-4 w-4 shrink-0 text-fg-muted"
                          strokeWidth={1.75}
                        />
                        <span>导演与美术风格库</span>
                      </span>
                      {composerStyleRefs.length > 0 && (
                        <span className="rounded-[5px] border border-accent/30 bg-accent-soft px-1.5 py-0.5 font-mono text-[11px] leading-none text-accent tabular-nums">
                          {composerStyleRefs.length}
                        </span>
                      )}
                    </button>
                    <div className="my-1 border-t border-line" />
                    <McpPlusMenuSection onCloseMenu={() => setPlusMenuOpen(false)} />
                  </div>
                )}

                <button
                  type="button"
                  aria-haspopup="menu"
                  aria-expanded={plusMenuOpen}
                  aria-label="添加参考、角色卡或外部连接器"
                  onClick={() => {
                    setPlusMenuOpen((v) => !v);
                    setAgentModelMenuOpen(false);
                    setAgentThinkingMenuOpen(false);
                    setMediaTierMenuOpen(false);
                    setGenModeMenuOpen(false);
                    setCompactSettingsOpen(false);
                  }}
                  title="添加参考、角色卡或外部连接器"
                  className={`flex h-[26px] w-[26px] items-center justify-center rounded-full border transition-colors cursor-pointer ${
                    plusMenuOpen
                      ? 'border-line-strong bg-control text-fg'
                      : 'border-line bg-control/75 text-fg-muted hover:border-line-strong hover:bg-panel hover:text-fg'
                  }`}
                >
                  <Plus className="h-3.5 w-3.5" strokeWidth={1.75} />
                </button>
              </div>

              {/* Agent Base Model Chip */}
              <div ref={agentModelMenuRef} className="relative shrink-0">
                {agentModelMenuOpen && (
                  <div
                    style={{ zIndex: LAYERS.INLINE_POPOVER }}
                    className="lumen-anim-popover-up-left absolute bottom-full left-0 mb-2 w-56 rounded-[12px] border border-line-strong bg-elevated p-1 text-[12px] text-fg shadow-lm-lg"
                  >
                    {AGENT_MODEL_OPTIONS.map((opt) => {
                      const isSelected = opt.id === agentModel;
                      const optConfigured =
                        !providerStatus.loaded ||
                        isAgentProviderConfigured(opt.id, providerStatus);
                      return (
                        <button
                          key={opt.id}
                          type="button"
                          title={
                            optConfigured
                              ? opt.desc
                              : `${opt.desc}（${isVolcengineAgentModel(opt.id) ? '需先配置火山方舟 API Key' : '需先配置 DeepSeek API Key'}）`
                          }
                          onClick={() => {
                            setAgentModel(opt.id);
                            setAgentModelMenuOpen(false);
                          }}
                          className={`flex w-full items-center justify-between gap-2 rounded-[8px] px-2.5 py-1.5 text-left transition-colors cursor-pointer ${
                            isSelected
                              ? 'bg-control font-semibold text-fg'
                              : 'font-medium text-fg-muted hover:bg-hover hover:text-fg'
                          }`}
                        >
                          <span className="min-w-0 truncate">{opt.label}</span>
                          <span className="flex shrink-0 items-center gap-1">
                            {!optConfigured && (
                              <span className="rounded-[4px] border border-warn/30 bg-warn/10 px-1 py-0.2 text-[10px] font-normal text-warn">
                                需配 Key
                              </span>
                            )}
                            {isSelected && (
                              <Check className="h-3.5 w-3.5 shrink-0 text-accent" strokeWidth={2} />
                            )}
                          </span>
                        </button>
                      );
                    })}
                  </div>
                )}

                <button
                  type="button"
                  aria-haspopup="listbox"
                  aria-expanded={agentModelMenuOpen}
                  onClick={() => {
                    setAgentModelMenuOpen((v) => !v);
                    setAgentThinkingMenuOpen(false);
                    setMediaTierMenuOpen(false);
                    setGenModeMenuOpen(false);
                    setCompactSettingsOpen(false);
                    setPlusMenuOpen(false);
                  }}
                  title={`Agent 底座模型：${activeAgentModelOpt.label}`}
                  className={`inline-flex h-[26px] shrink-0 items-center whitespace-nowrap rounded-full border border-line bg-control/75 font-medium text-fg-muted transition-colors hover:border-line-strong hover:bg-panel hover:text-fg cursor-pointer ${
                    isUltraNarrowCollapsed
                      ? 'gap-0.5 px-1.5 text-[11px]'
                      : isCollapsedToSettingsPill
                        ? 'gap-1 px-1.5 text-[12px]'
                        : 'gap-1 px-2 text-[12px]'
                  }`}
                >
                  <span className="truncate">{activeAgentModelOpt.shortLabel}</span>
                  <ChevronDown
                    className={`h-3 w-3 shrink-0 opacity-70 transition-transform ${
                      agentModelMenuOpen ? 'rotate-180' : ''
                    }`}
                    strokeWidth={1.75}
                  />
                </button>
              </div>

              {isCollapsedToSettingsPill ? (
                /* Ultra-Narrow Single Consolidated Settings Capsule (keeps single row down to 310px!) */
                <button
                  ref={compactSettingsBtnRef}
                  type="button"
                  aria-expanded={compactSettingsOpen}
                  onClick={() => {
                    setCompactSettingsOpen((v) => !v);
                    setPlusMenuOpen(false);
                    setAgentModelMenuOpen(false);
                  }}
                  title={`运行选项：${activeGenModeOpt.label} · 思考${activeThinkingOpt.shortLabel} · 出片${activeMediaTierOpt.shortLabel} · 联网${agentWebSearch ? '开' : '关'}`}
                  className={`relative inline-flex h-[26px] shrink-0 items-center justify-center gap-1 whitespace-nowrap rounded-full border text-[12px] font-medium transition-colors cursor-pointer ${
                    showCompactSettingsLabel ? 'px-2' : 'w-[26px] px-0'
                  } ${
                    currentGenMode === 'auto'
                      ? 'border-warn/40 bg-warn/10 text-warn hover:bg-warn/16'
                      : compactSettingsOpen
                        ? 'border-line-strong bg-control text-fg'
                        : 'border-line bg-control/75 text-fg-muted hover:border-line-strong hover:bg-panel hover:text-fg'
                  }`}
                >
                  <SlidersHorizontal className="h-3.5 w-3.5 shrink-0" strokeWidth={1.75} />
                  {showCompactSettingsLabel && <span>选项</span>}
                  {currentGenMode !== 'auto' &&
                    (agentWebSearch || mediaQualityTier === 'economy' || currentGenMode === 'manual') && (
                      <span
                        aria-hidden="true"
                        className="absolute -top-0.5 -right-0.5 h-2 w-2 rounded-full border border-panel bg-accent"
                      />
                    )}
                </button>
              ) : (
                <>
                  {/* Official DeepSeek Thinking Intensity Chip */}
                  <div ref={agentThinkingMenuRef} className="relative shrink-0">
                    {agentThinkingMenuOpen && (
                      <div
                        style={{ zIndex: LAYERS.INLINE_POPOVER }}
                        className="lumen-anim-popover-up-left absolute bottom-full left-0 mb-2 w-40 rounded-[12px] border border-line-strong bg-elevated p-1 text-[12px] text-fg shadow-lm-lg"
                      >
                        {AGENT_THINKING_OPTIONS.map((opt) => {
                          const isSelected = opt.id === agentThinkingEffort;
                          return (
                            <button
                              key={opt.id}
                              type="button"
                              title={opt.desc}
                              onClick={() => {
                                setAgentThinkingEffort(opt.id);
                                setAgentThinkingMenuOpen(false);
                              }}
                              className={`flex w-full items-center justify-between gap-2 rounded-[8px] px-2.5 py-1.5 text-left transition-colors cursor-pointer ${
                                isSelected
                                  ? 'bg-control font-semibold text-fg'
                                  : 'text-fg-muted hover:bg-hover hover:text-fg'
                              }`}
                            >
                              <span className="inline-flex items-center gap-2">
                                {opt.id === 'auto' ? (
                                  <Sparkles className="h-3.5 w-3.5 text-accent" strokeWidth={1.75} />
                                ) : opt.id === 'none' ? (
                                  <TimerOff
                                    className="h-3.5 w-3.5 text-fg-faint"
                                    strokeWidth={1.75}
                                  />
                                ) : (
                                  <Timer className="h-3.5 w-3.5 text-fg-muted" strokeWidth={1.75} />
                                )}
                                <span>{opt.label}</span>
                              </span>
                              {isSelected && (
                                <Check className="h-3.5 w-3.5 shrink-0 text-accent" strokeWidth={2} />
                              )}
                            </button>
                          );
                        })}
                      </div>
                    )}

                    <button
                      type="button"
                      aria-haspopup="listbox"
                      aria-expanded={agentThinkingMenuOpen}
                      onClick={() => {
                        setAgentThinkingMenuOpen((v) => !v);
                        setAgentModelMenuOpen(false);
                        setMediaTierMenuOpen(false);
                        setGenModeMenuOpen(false);
                        setPlusMenuOpen(false);
                      }}
                      title={`思考强度：${activeThinkingOpt.label}（${activeThinkingOpt.desc}）`}
                      className={`inline-flex h-[26px] shrink-0 items-center whitespace-nowrap rounded-full border border-line bg-control/75 text-[12px] font-medium text-fg-muted transition-colors hover:border-line-strong hover:bg-panel hover:text-fg cursor-pointer ${
                        thinkingLabelMode === 'icon' ? 'w-[26px] justify-center px-0' : 'gap-1 px-2'
                      }`}
                    >
                      {activeThinkingOpt.id === 'auto' ? (
                        <Sparkles className="h-3.5 w-3.5 shrink-0 text-accent" strokeWidth={1.75} />
                      ) : (
                        <AgentSignalBars bars={activeThinkingOpt.bars} />
                      )}
                      {thinkingLabelMode !== 'icon' && (
                        <span>
                          {thinkingLabelMode === 'short'
                            ? activeThinkingOpt.shortLabel
                            : `思考 · ${activeThinkingOpt.shortLabel}`}
                        </span>
                      )}
                    </button>
                  </div>

                  {/* Media Generation Quality Tier Chip */}
                  <div ref={mediaTierMenuRef} className="relative shrink-0">
                    {mediaTierMenuOpen && (
                      <div
                        style={{ zIndex: LAYERS.INLINE_POPOVER }}
                        className="lumen-anim-popover-up-left absolute bottom-full left-1/2 mb-2 w-44 max-w-[calc(100vw-24px)] -translate-x-1/2 rounded-[12px] border border-line-strong bg-elevated p-1 text-[12px] text-fg shadow-lm-lg"
                      >
                        {MEDIA_QUALITY_TIER_OPTIONS.map((opt) => {
                          const isSelected = opt.id === mediaQualityTier;
                          return (
                            <button
                              key={opt.id}
                              type="button"
                              title={opt.desc}
                              onClick={() => handleSelectDrawerMediaTier(opt.id)}
                              className={`flex w-full items-center justify-between gap-2 rounded-[8px] px-2.5 py-1.5 text-left transition-colors cursor-pointer ${
                                isSelected
                                  ? 'bg-control font-semibold text-fg'
                                  : 'font-medium text-fg-muted hover:bg-hover hover:text-fg'
                              }`}
                            >
                              <span className="inline-flex min-w-0 items-center gap-1.5 truncate">
                                {opt.id === 'economy' ? (
                                  <Zap className="h-3.5 w-3.5 shrink-0 text-ok" strokeWidth={1.75} />
                                ) : opt.id === 'quality' ? (
                                  <Gem className="h-3.5 w-3.5 shrink-0 text-fg-muted" strokeWidth={1.75} />
                                ) : (
                                  <Layers className="h-3.5 w-3.5 shrink-0 text-accent" strokeWidth={1.75} />
                                )}
                                <span className="truncate">{opt.label}</span>
                              </span>
                              {isSelected && (
                                <Check className="h-3.5 w-3.5 shrink-0 text-accent" strokeWidth={2} />
                              )}
                            </button>
                          );
                        })}
                      </div>
                    )}

                    <button
                      type="button"
                      aria-haspopup="listbox"
                      aria-expanded={mediaTierMenuOpen}
                      onClick={() => {
                        setMediaTierMenuOpen((v) => !v);
                        setAgentThinkingMenuOpen(false);
                        setAgentModelMenuOpen(false);
                        setGenModeMenuOpen(false);
                        setPlusMenuOpen(false);
                      }}
                      title={`默认出片档位：${activeMediaTierOpt.label}（${activeMediaTierOpt.desc}）`}
                      className={`inline-flex h-[26px] shrink-0 items-center whitespace-nowrap rounded-full border text-[12px] font-medium transition-colors cursor-pointer ${
                        mediaTierLabelMode === 'icon' ? 'w-[26px] justify-center px-0' : 'gap-1 px-2'
                      } ${
                        activeMediaTierOpt.id === 'economy'
                          ? 'border-ok/35 bg-ok/10 text-ok hover:bg-ok/16'
                          : 'border-line bg-control/75 text-fg-muted hover:border-line-strong hover:bg-panel hover:text-fg'
                      }`}
                    >
                      {activeMediaTierOpt.id === 'economy' ? (
                        <Zap className="h-3.5 w-3.5 shrink-0" strokeWidth={1.75} />
                      ) : activeMediaTierOpt.id === 'quality' ? (
                        <Gem className="h-3.5 w-3.5 shrink-0 text-fg-muted" strokeWidth={1.75} />
                      ) : (
                        <Layers className="h-3.5 w-3.5 shrink-0 text-accent" strokeWidth={1.75} />
                      )}
                      {mediaTierLabelMode !== 'icon' && (
                        <span>
                          {mediaTierLabelMode === 'short'
                            ? activeMediaTierOpt.shortLabel
                            : `出片 · ${activeMediaTierOpt.shortLabel}`}
                        </span>
                      )}
                    </button>
                  </div>

                  {/* Execution Confirmation Mode Chip */}
                  <GenerationModeChip
                    open={genModeMenuOpen}
                    compact={isCompactGenMode}
                    variant="drawer"
                    onToggle={() => {
                      setGenModeMenuOpen((v) => !v);
                      setMediaTierMenuOpen(false);
                      setAgentThinkingMenuOpen(false);
                      setAgentModelMenuOpen(false);
                      setPlusMenuOpen(false);
                    }}
                    onClose={() => setGenModeMenuOpen(false)}
                  />

                  {/* Smart Web Search Toggle Chip */}
                  <button
                    type="button"
                    aria-pressed={agentWebSearch}
                    onClick={() => setAgentWebSearch(!agentWebSearch)}
                    title="开启后支持实时联网搜索与网页抓取（¥0.005/次）"
                    className={`inline-flex h-[26px] shrink-0 items-center whitespace-nowrap rounded-full border text-[12px] font-medium transition-colors cursor-pointer ${
                      showWebSearchLabel ? 'gap-1 px-2' : 'w-[26px] justify-center px-0'
                    } ${
                      agentWebSearch
                        ? 'border-accent/35 bg-accent-soft text-accent'
                        : 'border-line bg-control/75 text-fg-muted hover:border-line-strong hover:bg-panel hover:text-fg'
                    }`}
                  >
                    <Globe className="h-3.5 w-3.5 shrink-0" strokeWidth={1.75} />
                    {showWebSearchLabel && <span>联网</span>}
                  </button>
                </>
              )}
            </div>

            {/* Bottom-Right Circle-to-Agent, Mic & Send / Stop */}
            <div className="flex shrink-0 items-center gap-0.5">
              <Tooltip label="圈画给 Agent" shortcut="A">
                <button
                  type="button"
                  onClick={() => {
                    setPlusMenuOpen(false);
                    setAgentModelMenuOpen(false);
                    setAgentThinkingMenuOpen(false);
                    setMediaTierMenuOpen(false);
                    setGenModeMenuOpen(false);
                    setCompactSettingsOpen(false);
                    setAtMatch(null);
                    setCanvasToolMode(canvasToolMode === 'annotate' ? 'select' : 'annotate');
                  }}
                  aria-label="圈画给 Agent"
                  className={`flex h-7 w-7 items-center justify-center rounded-full transition-colors cursor-pointer ${
                    canvasToolMode === 'annotate'
                      ? 'bg-accent-soft text-accent'
                      : 'text-fg-muted hover:bg-control hover:text-fg'
                  }`}
                >
                  <SquareDashedMousePointer className="h-4 w-4" strokeWidth={1.75} />
                </button>
              </Tooltip>

              <Tooltip label="语音输入">
                <button
                  type="button"
                  onClick={toggleDictation}
                  aria-label="语音输入"
                  className={`flex h-7 w-7 items-center justify-center rounded-full transition-colors cursor-pointer ${
                    dictating
                      ? 'bg-danger text-white animate-pulse'
                      : 'text-fg-muted hover:bg-control hover:text-fg'
                  }`}
                >
                  <Mic className="h-4 w-4" strokeWidth={1.75} />
                </button>
              </Tooltip>

              {isRunBusy && (
                <Tooltip label="停止本次回复">
                  <button
                    type="button"
                    onClick={onStopActiveRun}
                    aria-label="停止本次回复"
                    className="flex h-8 w-8 items-center justify-center rounded-full border border-line-strong bg-control text-fg transition-colors hover:bg-hover cursor-pointer"
                  >
                    <Square className="h-3 w-3 fill-current" />
                  </button>
                </Tooltip>
              )}

              {(!isRunBusy || canSendComposer) && (
                <button
                  type="button"
                  onClick={() => void onSendFromComposer(input)}
                  disabled={!canSendComposer}
                  title={
                    isWaitingApproval
                      ? '发送新指令（将取消上版待确认生成）'
                      : isRunBusy
                        ? '发送插话（将在下一步处理）'
                        : '发送 (Enter)'
                  }
                  aria-label="发送"
                  className="lm-press ml-0.5 inline-flex h-8 w-8 shrink-0 items-center justify-center rounded-full bg-cta text-cta-fg shadow-lm-cta transition-all hover:bg-cta-hover disabled:pointer-events-none disabled:opacity-45 cursor-pointer"
                >
                  {awaitingSendUploads ? (
                    <Loader2 className="h-4 w-4 animate-spin" />
                  ) : (
                    <ArrowUp className="h-4 w-4" strokeWidth={2} aria-hidden="true" />
                  )}
                </button>
              )}
            </div>
          </div>
        </div>
      )}
    </div>
  );
});

export function MainChatDrawer({
  willCollapse = false,
}: {
  willCollapse?: boolean;
}) {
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
  const receptionOpen = useCanvasStore((s) => s.receptionOpen);
  const setReceptionOpen = useCanvasStore((s) => s.setReceptionOpen);
  const activeThreadId = useCanvasStore((s) => s.activeThreadId);
  const setActiveThreadId = useCanvasStore((s) => s.setActiveThreadId);
  const createNewThreadInActiveCanvas = useCanvasStore((s) => s.createNewThreadInActiveCanvas);
  const renameThreadInActiveCanvas = useCanvasStore((s) => s.renameThreadInActiveCanvas);
  const deleteThreadInActiveCanvas = useCanvasStore((s) => s.deleteThreadInActiveCanvas);
  const updateThreadTitle = useCanvasStore((s) => s.updateThreadTitle);
  const threads = useCanvasStore((s) => s.threads);
  const addNode = useCanvasStore((s) => s.addNode);

  // Split nodePillSig (id/modality/title/thumb/url/color/lastVerTs ONLY — NO prompt/output.text)
  // gated on graphMetaVersion so 60–120Hz drags NEVER run this loop.
  const pillCacheRef = useRef<{ ver: number; key: string }>({ ver: -1, key: '' });
  const nodePillAndDupKey = useCanvasStore(
    useCallback((s) => {
      if (pillCacheRef.current.ver === s.graphMetaVersion) {
        return pillCacheRef.current.key;
      }
      let sig = '';
      const seenTitles = new Set<string>();
      let hasDup = false;
      for (const n of s.nodes) {
        if (n.hidden) continue;
        if (n.type === 'mediaNode') {
          const title = n.data.title;
          if (title) {
            if (seenTitles.has(title)) hasDup = true;
            else seenTitles.add(title);
          }
          const thumb = n.data.output?.thumbnail_url || '';
          const url = n.data.output?.url || '';
          const versions = n.data.output?.versions;
          const lastVerTs =
            versions && versions.length > 0
              ? (versions[versions.length - 1]?.created_at ?? '')
              : '';
          sig += `M:${n.id}:${n.data.modality}:${title}:${thumb}:${url}:${lastVerTs}|`;
        } else if (n.type === 'groupNode') {
          const title = n.data.title;
          if (title) {
            if (seenTitles.has(title)) hasDup = true;
            else seenTitles.add(title);
          }
          const members = (n.data.memberNodeIds ?? []).join(',');
          sig += `G:${n.id}:${title}:${n.data.color ?? 'slate'}:${members}|`;
        }
      }
      const key = `${hasDup ? '1' : '0'}\0${sig}`;
      pillCacheRef.current = { ver: s.graphMetaVersion, key };
      return key;
    }, []),
  );
  const hasDuplicateNodeTitles = nodePillAndDupKey.startsWith('1\0');
  const nodePillSig = nodePillAndDupKey.slice(2);

  const dupSelCacheRef = useRef<{ ver: number; sig: string }>({ ver: -1, sig: '' });
  const dupTitleSelectedSig = useCanvasStore(
    useCallback(
      (s) => {
        if (!hasDuplicateNodeTitles) return '';
        if (dupSelCacheRef.current.ver === s.graphMetaVersion) {
          return dupSelCacheRef.current.sig;
        }
        let sig = '';
        for (const n of s.nodes) {
          if (!n.hidden && n.selected && (n.type === 'mediaNode' || n.type === 'groupNode')) {
            sig += `${n.id},`;
          }
        }
        dupSelCacheRef.current = { ver: s.graphMetaVersion, sig };
        return sig;
      },
      [hasDuplicateNodeTitles],
    ),
  );

  const resolvedTheme = usePreferencesStore((s) => s.resolvedTheme);
  const isDark = resolvedTheme === 'dark';

  const receptionThread = threads.find((th) => th.role === 'reception_desk') ?? threads[0];
  const currentThread = threads.find((th) => th.id === activeThreadId) ?? receptionThread;
  const currentThreadId = currentThread?.id ?? '';
  const currentThreadIdRef = useRef(currentThreadId);
  currentThreadIdRef.current = currentThreadId;
  const receptionOpenRef = useRef(receptionOpen);
  receptionOpenRef.current = receptionOpen;

  useEffect(() => {
    if (currentThreadId) {
      useRuntimeStore.getState().syncComposerActiveThread(currentThreadId);
    }
  }, [currentThreadId]);

  const messages = useRuntimeStore((s) =>
    currentThreadId ? (s.messagesByThread[currentThreadId] ?? EMPTY_MESSAGES) : EMPTY_MESSAGES,
  );
  const hasMoreOlderMessages = useRuntimeStore((s) =>
    currentThreadId ? Boolean(s.messagesHasMoreByThread[currentThreadId]) : false,
  );
  const loadingOlderMessages = useRuntimeStore((s) =>
    currentThreadId ? Boolean(s.loadingOlderMessagesByThread[currentThreadId]) : false,
  );
  const prependOlderThreadMessages = useRuntimeStore((s) => s.prependOlderThreadMessages);
  const setLoadingOlderMessages = useRuntimeStore((s) => s.setLoadingOlderMessages);
  const pendingConfirmations = useRuntimeStore((s) => s.pendingConfirmations);
  const confirmingRequestIds = useRuntimeStore((s) => s.confirmingRequestIds);
  const setConfirmingRequest = useRuntimeStore((s) => s.setConfirmingRequest);
  const setPendingConfirmationError = useRuntimeStore((s) => s.setPendingConfirmationError);
  const queuedSteers = useRuntimeStore((s) => s.queuedSteers);
  const currentContextUsage = useRuntimeStore((s) =>
    currentThreadId ? s.threadContextUsage[currentThreadId] : undefined,
  );
  const isCompactHeaderMeter = useRuntimeStore((s) => s.receptionWidth < 390);
  const taskBoard = useRuntimeStore((s) => s.taskBoard);
  const activeRunsByThread = useRuntimeStore((s) => s.activeRunsByThread);
  const setActiveRun = useRuntimeStore((s) => s.setActiveRun);
  const appendThreadMessage = useRuntimeStore((s) => s.appendThreadMessage);
  const reconcileUserMessageId = useRuntimeStore((s) => s.reconcileUserMessageId);
  const startThreadStreaming = useRuntimeStore((s) => s.startThreadStreaming);
  const clearThreadStreaming = useRuntimeStore((s) => s.clearThreadStreaming);
  const clearThreadSuggestions = useRuntimeStore((s) => s.clearThreadSuggestions);
  const markRunMessagesReverted = useRuntimeStore((s) => s.markRunMessagesReverted);
  const resolvePendingConfirmation = useRuntimeStore((s) => s.resolvePendingConfirmation);
  const removeQueuedSteer = useRuntimeStore((s) => s.removeQueuedSteer);
  const setThreadContextUsage = useRuntimeStore((s) => s.setThreadContextUsage);
  const requestViewportFocus = useRuntimeStore((s) => s.requestViewportFocus);
  const showToast = useRuntimeStore((s) => s.showToast);
  const openSettingsModal = useRuntimeStore((s) => s.openSettingsModal);
  const openFullscreenNode = useRuntimeStore((s) => s.openFullscreenNode);
  const openLibraryDrawer = useRuntimeStore((s) => s.openLibraryDrawer);
  const openCharacterModal = useRuntimeStore((s) => s.openCharacterModal);
  const pulseHighlightNode = useRuntimeStore((s) => s.pulseHighlightNode);
  const setNodeRuntime = useRuntimeStore((s) => s.setNodeRuntime);

  const { t } = useI18n();

  const [threadMenuOpen, setThreadMenuOpen] = useState(false);
  const [headerRenaming, setHeaderRenaming] = useState(false);
  const [headerRenameText, setHeaderRenameText] = useState('');
  const [menuRenamingThreadId, setMenuRenamingThreadId] = useState<string | null>(null);
  const [menuRenameText, setMenuRenameText] = useState('');
  const [deleteThreadTarget, setDeleteThreadTarget] = useState<{
    id: string;
    title: string;
  } | null>(null);
  const [deletingThread, setDeletingThread] = useState(false);

  const [copiedId, setCopiedId] = useState<string | null>(null);
  const [inFlightSendCount, setInFlightSendCount] = useState(0);
  const [openThinkingIds, setOpenThinkingIds] = useState<Record<string, boolean>>({});
  const [reactionPickerMsgId, setReactionPickerMsgId] = useState<string | null>(null);
  const [reactionsByMsg, setReactionsByMsg] = useState<Record<string, string[]>>({});
  const [moreMenuMsgId, setMoreMenuMsgId] = useState<string | null>(null);
  const [revertingRunId, setRevertingRunId] = useState<string | null>(null);
  const [approvingRunId, setApprovingRunId] = useState<string | null>(null);
  const [rejectingRunId, setRejectingRunId] = useState<string | null>(null);
  const confirmingRequestId = Object.keys(confirmingRequestIds)[0] ?? null;
  const [compactingThread, setCompactingThread] = useState(false);
  const [downloadingActionKey, setDownloadingActionKey] = useState<string | null>(null);
  const [busySteerId, setBusySteerId] = useState<string | null>(null);

  const composerBridgeRef = useRef<DrawerComposerBridge | null>(null);
  const composerContainerRef = useRef<HTMLDivElement | null>(null);
  const scrollContainerRef = useRef<HTMLDivElement | null>(null);
  const autoFollowRef = useRef(true);
  const isProgrammaticScrollRef = useRef(false);
  const programmaticScrollTokenRef = useRef(0);
  const pendingPrependAnchorRef = useRef<{
    tid: string;
    anchorIdx: number;
    willBeVirtualized: boolean;
    prevScrollHeight: number;
    prevScrollTop: number;
  } | null>(null);
  const smoothScrollingToBottomRef = useRef(false);
  const smoothScrollResetTimerRef = useRef<number | null>(null);
  const lastScrollTopRef = useRef(0);
  const lastMaxScrollTopRef = useRef(0);
  const pendingAutoScrollRafRef = useRef<number | null>(null);
  const activeTurnRafRef = useRef<number | null>(null);
  const touchStartYRef = useRef<number | null>(null);
  const jumpHighlightTimerRef = useRef<number | null>(null);
  const jumpScrollEndCleanupRef = useRef<(() => void) | null>(null);
  const showScrollToBottomRef = useRef(false);
  const [showScrollToBottom, setShowScrollToBottom] = useState(false);
  const updateShowScrollToBottom = useCallback((next: boolean) => {
    if (showScrollToBottomRef.current === next) return;
    showScrollToBottomRef.current = next;
    setShowScrollToBottom(next);
  }, []);
  const [activeTurnMsgId, setActiveTurnMsgId] = useState<string | null>(null);
  const [highlightedMsgId, setHighlightedMsgId] = useState<string | null>(null);
  const threadMenuRef = useRef<HTMLDivElement | null>(null);
  const headerRenameInputRef = useRef<HTMLInputElement | null>(null);
  const headerRenameDoneRef = useRef(false);
  const menuRenameInputRef = useRef<HTMLInputElement | null>(null);
  const headerClickTimerRef = useRef<number | null>(null);

  // Primitive stream indicators ONLY (zero re-renders on token deltas!)
  const activeStreamMeta = useChatStreamStore((s) => {
    if (!receptionOpen || !currentThreadId) return '';
    const st = s.streamingByThread[currentThreadId];
    if (!st) return '';
    return `1:${st.runId ?? ''}`;
  });
  const hasActiveStreamForThread = activeStreamMeta.length > 0;
  const activeStreamRunId = hasActiveStreamForThread ? activeStreamMeta.slice(2) || null : null;

  const streamingThreadIdsKey = useChatStreamStore((s) => {
    if (!receptionOpen || !threadMenuOpen) return '';
    return Object.keys(s.streamingByThread).sort().join(',');
  });
  const streamingThreadIdsSet = useMemo(
    () => (streamingThreadIdsKey ? new Set(streamingThreadIdsKey.split(',')) : EMPTY_STR_SET),
    [streamingThreadIdsKey],
  );

  useEscapeLayer(
    receptionOpen && Boolean(menuRenamingThreadId),
    () => {
      setMenuRenamingThreadId(null);
      setMenuRenameText('');
    },
    LAYERS.INLINE_POPOVER + 2,
  );

  useEscapeLayer(
    receptionOpen && headerRenaming,
    () => {
      headerRenameDoneRef.current = true;
      setHeaderRenaming(false);
      setHeaderRenameText('');
      return true;
    },
    LAYERS.INLINE_POPOVER + 1,
  );

  const anyInlineMenuOpen = Boolean(threadMenuOpen || reactionPickerMsgId || moreMenuMsgId);

  useEscapeLayer(
    receptionOpen && anyInlineMenuOpen,
    () => {
      setThreadMenuOpen(false);
      setReactionPickerMsgId(null);
      setMoreMenuMsgId(null);
    },
    LAYERS.INLINE_POPOVER,
  );

  useEffect(() => {
    if (!receptionOpen) {
      headerRenameDoneRef.current = true;
      setThreadMenuOpen(false);
      setReactionPickerMsgId(null);
      setMoreMenuMsgId(null);
      setHeaderRenaming(false);
      setMenuRenamingThreadId(null);
    }
  }, [receptionOpen]);

  useEffect(() => {
    return () => {
      if (headerClickTimerRef.current) window.clearTimeout(headerClickTimerRef.current);
    };
  }, []);

  useEffect(() => {
    if (headerRenaming && headerRenameInputRef.current) {
      const el = headerRenameInputRef.current;
      el.focus({ preventScroll: true });
      el.select();
    }
  }, [headerRenaming]);

  useEffect(() => {
    if (menuRenamingThreadId && menuRenameInputRef.current) {
      const el = menuRenameInputRef.current;
      el.focus({ preventScroll: true });
      el.select();
    }
  }, [menuRenamingThreadId]);

  useEffect(() => {
    if (!threadMenuOpen) {
      setMenuRenamingThreadId(null);
      setMenuRenameText('');
    }
  }, [threadMenuOpen]);

  // Close drawer header / message popovers on outside click
  useEffect(() => {
    if (!anyInlineMenuOpen) return;
    const onDown = (e: PointerEvent) => {
      const tgt = e.target as Node | null;
      if (threadMenuOpen && threadMenuRef.current && tgt && !threadMenuRef.current.contains(tgt)) {
        setThreadMenuOpen(false);
      }
      if (reactionPickerMsgId && !(tgt instanceof Element && tgt.closest('[data-msg-react]'))) {
        setReactionPickerMsgId(null);
      }
      if (moreMenuMsgId && !(tgt instanceof Element && tgt.closest('[data-msg-more]'))) {
        setMoreMenuMsgId(null);
      }
    };
    window.addEventListener('pointerdown', onDown, true);
    return () => window.removeEventListener('pointerdown', onDown, true);
  }, [anyInlineMenuOpen, threadMenuOpen, reactionPickerMsgId, moreMenuMsgId]);

  const { nodesById, nodesByTitle, allMentionableNodes } = useMemo(() => {
    void nodePillSig;
    const selectedSet = new Set(
      dupTitleSelectedSig ? dupTitleSelectedSig.slice(0, -1).split(',') : [],
    );
    const byId = new Map<string, LumenNode>();
    const byTitle = new Map<string, LumenNode>();
    const titleIdxMap = new Map<string, number>();
    const mentionable: LumenNode[] = [];
    const curNodes = useCanvasStore.getState().nodes;
    for (let idx = 0; idx < curNodes.length; idx += 1) {
      const n = curNodes[idx];
      if (n.hidden) continue;
      if (n.type === 'mediaNode' || n.type === 'groupNode') {
        byId.set(n.id, n);
        const title = n.data.title;
        if (title) {
          const existing = byTitle.get(title);
          const existIdx = titleIdxMap.get(title) ?? -1;
          if (
            !existing ||
            shouldPreferNodeForTitle(n, idx, existing, existIdx, selectedSet)
          ) {
            byTitle.set(title, n);
            titleIdxMap.set(title, idx);
          }
        }
        mentionable.push(n);
      }
    }
    return {
      nodesById: byId,
      nodesByTitle: byTitle,
      allMentionableNodes: mentionable,
    };
  }, [dupTitleSelectedSig, nodePillSig]);

  const hasUserTurns = useMemo(() => messages.some((m) => m.role === 'user'), [messages]);

  const currentThreadRun = currentThread ? activeRunsByThread[currentThread.id] : undefined;
  const threadRunId = currentThreadRun?.runId ?? activeStreamRunId ?? null;
  const threadRunStatus = currentThreadRun?.status ?? (hasActiveStreamForThread ? 'running' : null);

  const isRunBusy =
    Boolean(threadRunId) &&
    (threadRunStatus === 'running' ||
      threadRunStatus === 'planning' ||
      threadRunStatus === 'waiting_generation' ||
      threadRunStatus === 'waiting_approval');
  const isLiveRunBusy = Boolean(hasActiveStreamForThread || isRunBusy);

  const { activeRunTaskBoard, backgroundLandingTaskBoard } = useMemo(() => {
    if (!currentThread) {
      return {
        activeRunTaskBoard: [] as TaskBoardItem[],
        backgroundLandingTaskBoard: [] as TaskBoardItem[],
      };
    }
    const knownRunIds = new Set<string>();
    if (threadRunId) knownRunIds.add(threadRunId);
    for (const m of messages) {
      if (m.runId) knownRunIds.add(m.runId);
    }
    const threadScoped =
      currentThread.role === 'reception_desk'
        ? taskBoard.filter(
            (tk) =>
              tk.threadId === currentThread.id ||
              (!tk.threadId && (!tk.runId || knownRunIds.has(tk.runId))),
          )
        : taskBoard.filter(
            (tk) =>
              tk.threadId === currentThread.id ||
              Boolean(tk.runId && knownRunIds.has(tk.runId)),
          );
    const isGracefulLandingLive = (tk: TaskBoardItem) =>
      Boolean(tk.gracefulLanding) && (tk.status === 'running' || tk.status === 'ready');
    const isTaskLive = (tk: TaskBoardItem) =>
      tk.status === 'running' ||
      tk.status === 'ready' ||
      isGracefulLandingLive(tk) ||
      (!tk.runId && tk.status === 'pending');
    const activeWorkScoped = threadScoped.filter(
      (tk) =>
        !tk.supersededUnapproved &&
        (threadRunId && isLiveRunBusy
          ? tk.runId === threadRunId || isTaskLive(tk)
          : isTaskLive(tk)),
    );
    const chosenIdxByNodeKey = new Map<string, number>();
    activeWorkScoped.forEach((tk, idx) => {
      if (!tk.targetNodeId) return;
      const key = `${tk.runId ?? '__manual__'}::b${tk.batchId ?? 1}::${tk.targetNodeId}`;
      const prevIdx = chosenIdxByNodeKey.get(key);
      if (prevIdx === undefined) {
        chosenIdxByNodeKey.set(key, idx);
        return;
      }
      const prevTask = activeWorkScoped[prevIdx];
      const prevHasMeaningfulState =
        prevTask.status === 'completed' ||
        prevTask.status === 'running' ||
        prevTask.status === 'ready' ||
        prevTask.status === 'pending';
      if (tk.status === 'cancelled' && prevHasMeaningfulState) {
        return;
      }
      chosenIdxByNodeKey.set(key, idx);
    });
    const deduped = activeWorkScoped.filter((tk, idx) => {
      if (!tk.targetNodeId) return true;
      return (
        chosenIdxByNodeKey.get(
          `${tk.runId ?? '__manual__'}::b${tk.batchId ?? 1}::${tk.targetNodeId}`,
        ) === idx
      );
    });

    const activeRunTasks: TaskBoardItem[] = [];
    const bgLandingTasks: TaskBoardItem[] = [];
    for (const tk of deduped) {
      const isHistoricalLanding =
        isGracefulLandingLive(tk) &&
        Boolean(tk.runId) &&
        (!isLiveRunBusy || (Boolean(threadRunId) && tk.runId !== threadRunId));
      if (isHistoricalLanding) {
        bgLandingTasks.push(tk);
      } else {
        activeRunTasks.push(tk);
      }
    }
    return {
      activeRunTaskBoard: activeRunTasks,
      backgroundLandingTaskBoard: bgLandingTasks,
    };
  }, [currentThread, isLiveRunBusy, messages, taskBoard, threadRunId]);

  const hasActiveOrPendingBoardTasks = useMemo(
    () =>
      activeRunTaskBoard.some(
        (tk) =>
          tk.status === 'running' ||
          tk.status === 'ready' ||
          (tk.status === 'pending' && (!tk.runId || isLiveRunBusy)),
      ) || backgroundLandingTaskBoard.length > 0,
    [activeRunTaskBoard, backgroundLandingTaskBoard.length, isLiveRunBusy],
  );

  const showTaskBoardInCurrent = Boolean(
    (activeRunTaskBoard.length > 0 || backgroundLandingTaskBoard.length > 0) &&
      (isLiveRunBusy || hasActiveOrPendingBoardTasks) &&
      (currentThread?.role === 'reception_desk' ||
        (currentThread?.role === 'general' && messages.length > 0)),
  );

  const visibleQueuedSteers = useMemo(() => {
    if (!currentThread) return [];
    return queuedSteers.filter((s) =>
      s.threadId ? s.threadId === currentThread.id : currentThread.id === receptionThread?.id,
    );
  }, [currentThread, queuedSteers, receptionThread?.id]);

  const latestThreadRunId = useMemo(() => {
    if (threadRunId) return threadRunId;
    for (let i = messages.length - 1; i >= 0; i -= 1) {
      if (messages[i]?.runId) return messages[i].runId!;
    }
    return null;
  }, [messages, threadRunId]);

  const visibleConfirmations = useMemo(() => {
    if (!currentThread) return [];
    return pendingConfirmations.filter((conf) => {
      const belongsToThread = conf.threadId
        ? conf.threadId === currentThread.id
        : currentThread.id === receptionThread?.id;
      if (!belongsToThread) return false;
      if (conf.status === 'pending' || conf.status === 'executing') return true;
      return Boolean(latestThreadRunId && conf.runId === latestThreadRunId);
    });
  }, [currentThread, latestThreadRunId, pendingConfirmations, receptionThread?.id]);

  // Dynamic virtualization for long threads (> 45 messages) using @tanstack/react-virtual
  const isVirtualized = messages.length > VIRTUALIZE_THRESHOLD;
  const messagesRef = useRef(messages);
  messagesRef.current = messages;
  const isVirtualizedRef = useRef(isVirtualized);
  isVirtualizedRef.current = isVirtualized;

  const getVirtualItemKey = useCallback(
    (index: number) => messages[index]?.id ?? index,
    [messages],
  );

  const rowVirtualizer = useVirtualizer({
    count: isVirtualized ? messages.length : 0,
    getScrollElement: () => scrollContainerRef.current,
    estimateSize: () => 180,
    overscan: 6,
    gap: 20,
    getItemKey: getVirtualItemKey,
    enabled: isVirtualized && receptionOpen,
  });

  rowVirtualizer.shouldAdjustScrollPositionOnItemSizeChange = (item, _delta, instance) => {
    if (autoFollowRef.current) return false;
    const scrollOffset = instance.scrollOffset ?? 0;
    if (!instance.itemSizeCache.has(item.key)) {
      return item.start < scrollOffset;
    }
    return item.end <= scrollOffset && instance.scrollDirection !== 'backward';
  };

  // Streaming-safe smart auto-scroll:
  // Any upward user scroll (even a single wheel notch, touch drag, scrollbar drag, or jump)
  // immediately disengages auto-follow so streaming deltas never yank the user back down.
  const cancelPendingAutoScroll = useCallback(() => {
    if (pendingAutoScrollRafRef.current !== null) {
      window.cancelAnimationFrame(pendingAutoScrollRafRef.current);
      pendingAutoScrollRafRef.current = null;
    }
  }, []);

  const clearSmoothScrollGuard = useCallback(() => {
    smoothScrollingToBottomRef.current = false;
    if (smoothScrollResetTimerRef.current !== null) {
      window.clearTimeout(smoothScrollResetTimerRef.current);
      smoothScrollResetTimerRef.current = null;
    }
  }, []);

  const beginProgrammaticScroll = useCallback((): number => {
    programmaticScrollTokenRef.current += 1;
    isProgrammaticScrollRef.current = true;
    return programmaticScrollTokenRef.current;
  }, []);

  const endProgrammaticScroll = useCallback((token: number) => {
    if (programmaticScrollTokenRef.current === token) {
      isProgrammaticScrollRef.current = false;
    }
  }, []);

  const clearJumpScrollEndListener = useCallback(() => {
    if (jumpScrollEndCleanupRef.current) {
      jumpScrollEndCleanupRef.current();
      jumpScrollEndCleanupRef.current = null;
    }
  }, []);

  const disengageAutoFollow = useCallback(() => {
    cancelPendingAutoScroll();
    clearSmoothScrollGuard();
    clearJumpScrollEndListener();
    programmaticScrollTokenRef.current += 1;
    autoFollowRef.current = false;
    isProgrammaticScrollRef.current = false;
    rowVirtualizer.cancelScroll();
  }, [
    cancelPendingAutoScroll,
    clearJumpScrollEndListener,
    clearSmoothScrollGuard,
    rowVirtualizer,
  ]);

  const syncActiveTurnFromScroll = useCallback(() => {
    const el = scrollContainerRef.current;
    if (!el) return;
    const curMsgs = messagesRef.current;
    const distanceFromBottom = el.scrollHeight - el.scrollTop - el.clientHeight;
    if (distanceFromBottom <= 24) {
      let lastUserId: string | null = null;
      for (let i = curMsgs.length - 1; i >= 0; i -= 1) {
        if (curMsgs[i]?.role === 'user') {
          lastUserId = curMsgs[i].id;
          break;
        }
      }
      setActiveTurnMsgId((prev) => (prev === lastUserId ? prev : lastUserId));
      return;
    }

    const userNodes = el.querySelectorAll<HTMLElement>('[data-chat-user-msg-id]');
    const containerTop = el.getBoundingClientRect().top;
    let activeId: string | null = null;

    for (let i = 0; i < userNodes.length; i += 1) {
      const node = userNodes[i];
      const relTop = node.getBoundingClientRect().top - containerTop;
      if (relTop <= 112) {
        activeId = node.dataset.chatUserMsgId ?? activeId;
      } else {
        break;
      }
    }

    if (activeId === null) {
      if (isVirtualizedRef.current) {
        const virtualItems = rowVirtualizer.getVirtualItems();
        const firstIdx = virtualItems[0]?.index ?? 0;
        for (let i = Math.min(firstIdx, curMsgs.length - 1); i >= 0; i -= 1) {
          if (curMsgs[i]?.role === 'user') {
            activeId = curMsgs[i].id;
            break;
          }
        }
      }
      if (activeId === null) {
        activeId = userNodes[0]?.dataset.chatUserMsgId ?? null;
      }
    }

    setActiveTurnMsgId((prev) => (prev === activeId ? prev : activeId));
  }, [rowVirtualizer]);

  const scrollFeedToBottom = useCallback(
    (behavior: 'auto' | 'smooth' = 'auto') => {
      const el = scrollContainerRef.current;
      cancelPendingAutoScroll();
      clearSmoothScrollGuard();
      clearJumpScrollEndListener();
      programmaticScrollTokenRef.current += 1;
      isProgrammaticScrollRef.current = false;
      rowVirtualizer.cancelScroll();
      autoFollowRef.current = true;
      updateShowScrollToBottom(false);
      if (!el) return;

      if (behavior === 'smooth') {
        smoothScrollingToBottomRef.current = true;
        el.scrollTo({ top: el.scrollHeight, behavior: 'smooth' });
        // Safety fallback so rapid streaming resumes sticking once smooth animation settles
        smoothScrollResetTimerRef.current = window.setTimeout(() => {
          smoothScrollResetTimerRef.current = null;
          if (smoothScrollingToBottomRef.current) {
            smoothScrollingToBottomRef.current = false;
            const cur = scrollContainerRef.current;
            if (cur && autoFollowRef.current) {
              const token = beginProgrammaticScroll();
              cur.scrollTop = cur.scrollHeight;
              lastScrollTopRef.current = cur.scrollTop;
              lastMaxScrollTopRef.current = Math.max(0, cur.scrollHeight - cur.clientHeight);
              syncActiveTurnFromScroll();
              window.requestAnimationFrame(() => {
                endProgrammaticScroll(token);
              });
            }
          }
        }, 480);
        return;
      }

      const token = beginProgrammaticScroll();
      el.scrollTop = el.scrollHeight;
      lastScrollTopRef.current = el.scrollTop;
      lastMaxScrollTopRef.current = Math.max(0, el.scrollHeight - el.clientHeight);
      syncActiveTurnFromScroll();
      window.requestAnimationFrame(() => {
        endProgrammaticScroll(token);
      });
    },
    [
      beginProgrammaticScroll,
      cancelPendingAutoScroll,
      clearJumpScrollEndListener,
      clearSmoothScrollGuard,
      endProgrammaticScroll,
      rowVirtualizer,
      syncActiveTurnFromScroll,
      updateShowScrollToBottom,
    ],
  );

  // Keep feed pinned to bottom when the composer grows (e.g. auto-attaching a clicked canvas node)
  // so bottom confirmation / approval buttons are never pushed below the fold.
  useEffect(() => {
    const composerEl = composerContainerRef.current;
    if (!composerEl || typeof ResizeObserver === 'undefined') return;
    let lastHeight = composerEl.getBoundingClientRect().height;
    const ro = new ResizeObserver((entries) => {
      const entry = entries[0];
      if (!entry) return;
      const nextHeight = entry.contentRect.height;
      const grew = nextHeight > lastHeight + 0.5;
      lastHeight = nextHeight;
      if (!grew || !receptionOpenRef.current || !autoFollowRef.current) return;
      const sc = scrollContainerRef.current;
      if (!sc) return;
      const token = beginProgrammaticScroll();
      sc.scrollTop = sc.scrollHeight;
      lastScrollTopRef.current = sc.scrollTop;
      lastMaxScrollTopRef.current = Math.max(0, sc.scrollHeight - sc.clientHeight);
      updateShowScrollToBottom(false);
      window.requestAnimationFrame(() => {
        endProgrammaticScroll(token);
      });
    });
    ro.observe(composerEl);
    return () => ro.disconnect();
  }, [beginProgrammaticScroll, endProgrammaticScroll, updateShowScrollToBottom]);

  // Auto-dismiss transient 'delivered' composer banner after 2500ms
  const composerBanner = useRuntimeStore((s) => s.composerBanner);
  useEffect(() => {
    if (composerBanner?.kind !== 'delivered') return;
    const target = composerBanner;
    const delayMs =
      typeof target.expiresAt === 'number'
        ? Math.max(0, target.expiresAt - Date.now())
        : 2500;
    const timer = window.setTimeout(() => {
      const cur = useRuntimeStore.getState().composerBanner;
      if (
        cur === target ||
        (cur?.kind === 'delivered' && cur.agentText === target.agentText)
      ) {
        useRuntimeStore.getState().setComposerBanner(null);
      }
    }, delayMs);
    return () => window.clearTimeout(timer);
  }, [composerBanner]);

  const handleAutoFollowContentGrowth = useCallback(() => {
    if (!receptionOpenRef.current) return;
    const el = scrollContainerRef.current;
    if (!el) return;
    if (!autoFollowRef.current) {
      // Skip synchronous scrollHeight/scrollTop/clientHeight layout reads once button is visible
      if (showScrollToBottomRef.current) return;
      const distanceFromBottom = el.scrollHeight - el.scrollTop - el.clientHeight;
      if (el.scrollHeight - el.clientHeight > 60 && distanceFromBottom > 96) {
        updateShowScrollToBottom(true);
      }
      return;
    }
    if (smoothScrollingToBottomRef.current) return;
    scrollFeedToBottom('auto');
  }, [scrollFeedToBottom, updateShowScrollToBottom]);

  const handleFeedWheel = useCallback(
    (e: React.WheelEvent<HTMLDivElement>) => {
      const shouldInterruptJump =
        !autoFollowRef.current && isProgrammaticScrollRef.current && e.deltaY !== 0;
      if (shouldInterruptJump) {
        disengageAutoFollow();
        return;
      }
      if (e.deltaY < 0) {
        const el = scrollContainerRef.current;
        if (el && el.scrollHeight > el.clientHeight + 2) {
          disengageAutoFollow();
        }
      }
    },
    [disengageAutoFollow],
  );

  const handleFeedTouchStart = useCallback((e: React.TouchEvent<HTMLDivElement>) => {
    touchStartYRef.current = e.touches[0]?.clientY ?? null;
  }, []);

  const handleFeedTouchMove = useCallback(
    (e: React.TouchEvent<HTMLDivElement>) => {
      const startY = touchStartYRef.current;
      const curY = e.touches[0]?.clientY;
      if (startY === null || curY === undefined) return;
      const shouldInterruptJump =
        !autoFollowRef.current && isProgrammaticScrollRef.current && Math.abs(curY - startY) > 3;
      if (shouldInterruptJump) {
        disengageAutoFollow();
        return;
      }
      if (curY > startY + 3) {
        const el = scrollContainerRef.current;
        if (el && el.scrollHeight > el.clientHeight + 2) {
          disengageAutoFollow();
        }
      }
    },
    [disengageAutoFollow],
  );

  const handleFeedPointerDown = useCallback(
    (e: React.PointerEvent<HTMLDivElement>) => {
      const el = scrollContainerRef.current;
      if (!el) return;
      // Clicking/dragging on native or overlay vertical scrollbar immediately cancels auto-follow
      const rect = el.getBoundingClientRect();
      if (e.clientX > rect.left + el.clientWidth || e.clientX >= rect.right - 14) {
        disengageAutoFollow();
      }
    },
    [disengageAutoFollow],
  );

  const handleFeedKeyDown = useCallback(
    (e: React.KeyboardEvent<HTMLDivElement>) => {
      if (e.key !== 'PageUp' && e.key !== 'Home' && e.key !== 'ArrowUp') return;
      const tgt = e.target as HTMLElement | null;
      if (
        tgt &&
        (tgt.tagName === 'TEXTAREA' ||
          tgt.tagName === 'INPUT' ||
          tgt.tagName === 'SELECT' ||
          tgt.isContentEditable)
      ) {
        return;
      }
      const el = scrollContainerRef.current;
      if (el && el.scrollHeight > el.clientHeight + 2) {
        disengageAutoFollow();
      }
    },
    [disengageAutoFollow],
  );

  const handleFeedScroll = useCallback(() => {
    const el = scrollContainerRef.current;
    if (!el) return;
    const curMaxScrollTop = Math.max(0, el.scrollHeight - el.clientHeight);
    const distanceFromBottom = el.scrollHeight - el.scrollTop - el.clientHeight;
    const isScrollable = curMaxScrollTop > 60;

    if (smoothScrollingToBottomRef.current) {
      if (distanceFromBottom <= 16) {
        clearSmoothScrollGuard();
        autoFollowRef.current = true;
        updateShowScrollToBottom(false);
      }
    } else if (!isProgrammaticScrollRef.current) {
      if (el.scrollTop < lastScrollTopRef.current - 2) {
        const isResizeShrinkClamp =
          distanceFromBottom <= 4 && curMaxScrollTop < lastMaxScrollTopRef.current - 2;
        if (!isResizeShrinkClamp) {
          // User scrolled upward via scrollbar drag, trackpad momentum, or keyboard
          disengageAutoFollow();
        }
      } else if (distanceFromBottom <= 24) {
        // User explicitly scrolled back to the bottom
        autoFollowRef.current = true;
      }
    }

    lastScrollTopRef.current = el.scrollTop;
    lastMaxScrollTopRef.current = curMaxScrollTop;

    const shouldShowBtn =
      isScrollable && distanceFromBottom > 96 && !smoothScrollingToBottomRef.current;
    updateShowScrollToBottom(shouldShowBtn);

    // Skip O(N) DOM active-turn scan during programmatic auto-scroll
    if (!isProgrammaticScrollRef.current && activeTurnRafRef.current === null) {
      activeTurnRafRef.current = window.requestAnimationFrame(() => {
        activeTurnRafRef.current = null;
        syncActiveTurnFromScroll();
      });
    }
  }, [
    clearSmoothScrollGuard,
    disengageAutoFollow,
    syncActiveTurnFromScroll,
    updateShowScrollToBottom,
  ]);

  const handleJumpToMessage = useCallback(
    (messageId: string) => {
      const el = scrollContainerRef.current;
      if (!el || !messageId) return;
      disengageAutoFollow();

      if (isVirtualizedRef.current) {
        const targetIdx = messagesRef.current.findIndex((msg) => msg.id === messageId);
        if (targetIdx < 0) return;
        const token = beginProgrammaticScroll();
        rowVirtualizer.scrollToIndex(targetIdx, {
          align: 'start',
          behavior: 'smooth',
          onSettled: () => {
            const after = scrollContainerRef.current;
            if (after && programmaticScrollTokenRef.current === token) {
              lastScrollTopRef.current = after.scrollTop;
              lastMaxScrollTopRef.current = Math.max(0, after.scrollHeight - after.clientHeight);
            }
            window.requestAnimationFrame(() => {
              endProgrammaticScroll(token);
            });
          },
        });
      } else {
        const userNodes = el.querySelectorAll<HTMLElement>('[data-chat-user-msg-id]');
        let targetEl: HTMLElement | null = null;
        for (let i = 0; i < userNodes.length; i += 1) {
          if (userNodes[i]?.dataset.chatUserMsgId === messageId) {
            targetEl = userNodes[i];
            break;
          }
        }
        if (!targetEl) return;

        const targetTop =
          targetEl.getBoundingClientRect().top -
          el.getBoundingClientRect().top +
          el.scrollTop -
          16;
        const clampedTarget = Math.max(
          0,
          Math.min(targetTop, Math.max(0, el.scrollHeight - el.clientHeight)),
        );
        if (Math.abs(clampedTarget - el.scrollTop) >= 1) {
          const token = beginProgrammaticScroll();
          let settled = false;
          const finishJump = () => {
            if (settled) return;
            settled = true;
            clearJumpScrollEndListener();
            const after = scrollContainerRef.current;
            if (after && programmaticScrollTokenRef.current === token) {
              lastScrollTopRef.current = after.scrollTop;
              lastMaxScrollTopRef.current = Math.max(0, after.scrollHeight - after.clientHeight);
            }
            window.requestAnimationFrame(() => {
              endProgrammaticScroll(token);
            });
          };
          const hasScrollEnd = 'onscrollend' in window;
          const onScrollEnd = () => {
            finishJump();
          };
          const fallbackTimer = window.setTimeout(() => {
            finishJump();
          }, 600);
          if (hasScrollEnd) {
            el.addEventListener('scrollend', onScrollEnd, { once: true });
          }
          jumpScrollEndCleanupRef.current = () => {
            window.clearTimeout(fallbackTimer);
            if (hasScrollEnd) {
              el.removeEventListener('scrollend', onScrollEnd);
            }
          };
          el.scrollTo({ top: clampedTarget, behavior: 'smooth' });
        }
      }
      setActiveTurnMsgId(messageId);

      setHighlightedMsgId(null);
      window.requestAnimationFrame(() => {
        setHighlightedMsgId(messageId);
      });
      if (jumpHighlightTimerRef.current !== null) {
        window.clearTimeout(jumpHighlightTimerRef.current);
      }
      jumpHighlightTimerRef.current = window.setTimeout(() => {
        jumpHighlightTimerRef.current = null;
        setHighlightedMsgId(null);
      }, 1300);
    },
    [
      beginProgrammaticScroll,
      clearJumpScrollEndListener,
      disengageAutoFollow,
      endProgrammaticScroll,
      rowVirtualizer,
    ],
  );

  // Cursor-paginated older messages loader (BE-P0-9) preserving scroll offset
  const handleLoadOlderMessages = useCallback(async () => {
    const originCanvasId = useCanvasStore.getState().activeCanvasId || activeCanvasId;
    const tid = currentThreadIdRef.current;
    if (!originCanvasId || !tid) return;
    const rt = useRuntimeStore.getState();
    if (rt.loadingOlderMessagesByThread[tid] || !rt.messagesHasMoreByThread[tid]) return;
    const beforeId =
      rt.messagesOldestIdByThread[tid] ?? rt.messagesByThread[tid]?.[0]?.id ?? null;

    setLoadingOlderMessages(tid, true);
    try {
      const page = await fetchThreadMessagesApi(originCanvasId, tid, beforeId, 50);
      if (useCanvasStore.getState().activeCanvasId !== originCanvasId) return;
      const curRt = useRuntimeStore.getState();
      const hasLiveRunForThread = Boolean(
        curRt.activeRunsByThread[tid] || useChatStreamStore.getState().streamingByThread[tid],
      );
      const parsed = (page.messages ?? []).map((row) =>
        parseServerThreadMessage(row, { hasLiveRunForThread }),
      );

      const prevThreadMsgs = curRt.messagesByThread[tid] ?? [];
      const anchorMsgId = prevThreadMsgs[0]?.id ?? null;
      const prevLen = prevThreadMsgs.length;
      const isViewingTargetThread =
        currentThreadIdRef.current === tid && receptionOpenRef.current;
      const el = isViewingTargetThread ? scrollContainerRef.current : null;
      const prevScrollHeight = el ? el.scrollHeight : 0;
      const prevScrollTop = el ? el.scrollTop : 0;
      if (isViewingTargetThread) {
        disengageAutoFollow();
      }

      prependOlderThreadMessages(
        tid,
        parsed,
        Boolean(page.has_more),
        page.oldest_id ?? null,
      );

      if (currentThreadIdRef.current === tid && receptionOpenRef.current) {
        const nextThreadMsgs = useRuntimeStore.getState().messagesByThread[tid] ?? [];
        const addedCount = nextThreadMsgs.length - prevLen;
        const anchorIdx =
          anchorMsgId !== null
            ? nextThreadMsgs.findIndex((m) => m.id === anchorMsgId)
            : addedCount;
        const willBeVirtualized = nextThreadMsgs.length > VIRTUALIZE_THRESHOLD;

        if (el && addedCount > 0) {
          pendingPrependAnchorRef.current = {
            tid,
            anchorIdx,
            willBeVirtualized,
            prevScrollHeight,
            prevScrollTop,
          };
        } else {
          pendingPrependAnchorRef.current = null;
        }
      }
    } catch (err) {
      if (useCanvasStore.getState().activeCanvasId !== originCanvasId) return;
      showToast(err instanceof Error ? err.message : '加载更早历史消息失败', 'warning');
    } finally {
      setLoadingOlderMessages(tid, false);
    }
  }, [
    activeCanvasId,
    disengageAutoFollow,
    prependOlderThreadMessages,
    setLoadingOlderMessages,
    showToast,
  ]);

  // Synchronously restore prepend scroll anchor pre-paint (after useVirtualizer syncs options)
  useLayoutEffect(() => {
    const pending = pendingPrependAnchorRef.current;
    if (!pending) return;
    pendingPrependAnchorRef.current = null;

    const cur = scrollContainerRef.current;
    if (!receptionOpen || currentThreadId !== pending.tid || !cur) return;

    if (isVirtualized) {
      if (pending.anchorIdx <= 0) return;
      const token = beginProgrammaticScroll();
      rowVirtualizer.scrollToIndex(pending.anchorIdx, {
        align: 'start',
        behavior: 'auto',
        onSettled: () => {
          const after = scrollContainerRef.current;
          if (
            after &&
            currentThreadIdRef.current === pending.tid &&
            programmaticScrollTokenRef.current === token
          ) {
            lastScrollTopRef.current = after.scrollTop;
            lastMaxScrollTopRef.current = Math.max(0, after.scrollHeight - after.clientHeight);
            syncActiveTurnFromScroll();
          }
          window.requestAnimationFrame(() => {
            endProgrammaticScroll(token);
          });
        },
      });
    } else {
      const delta = cur.scrollHeight - pending.prevScrollHeight;
      if (delta > 0) {
        const token = beginProgrammaticScroll();
        cur.scrollTop = pending.prevScrollTop + delta;
        lastScrollTopRef.current = cur.scrollTop;
        lastMaxScrollTopRef.current = Math.max(0, cur.scrollHeight - cur.clientHeight);
        window.requestAnimationFrame(() => {
          endProgrammaticScroll(token);
        });
      }
    }
  }, [
    beginProgrammaticScroll,
    currentThreadId,
    endProgrammaticScroll,
    isVirtualized,
    messages,
    receptionOpen,
    rowVirtualizer,
    syncActiveTurnFromScroll,
  ]);

  // Cleanup scroll timers/rAFs on unmount
  useEffect(() => {
    return () => {
      cancelPendingAutoScroll();
      clearSmoothScrollGuard();
      clearJumpScrollEndListener();
      if (activeTurnRafRef.current !== null) {
        window.cancelAnimationFrame(activeTurnRafRef.current);
      }
      if (jumpHighlightTimerRef.current !== null) {
        window.clearTimeout(jumpHighlightTimerRef.current);
      }
    };
  }, [cancelPendingAutoScroll, clearJumpScrollEndListener, clearSmoothScrollGuard]);

  // Reset scroll follow when switching canvas/thread or re-opening the panel
  useLayoutEffect(() => {
    rowVirtualizer.cancelScroll();
    if (!receptionOpen) {
      cancelPendingAutoScroll();
      clearSmoothScrollGuard();
      clearJumpScrollEndListener();
      programmaticScrollTokenRef.current += 1;
      isProgrammaticScrollRef.current = false;
      return;
    }
    scrollFeedToBottom('auto');
  }, [
    activeCanvasId,
    cancelPendingAutoScroll,
    clearJumpScrollEndListener,
    clearSmoothScrollGuard,
    currentThread?.id,
    receptionOpen,
    rowVirtualizer,
    scrollFeedToBottom,
  ]);

  // Auto-follow non-stream feed updates ONLY while drawer is open and autoFollowRef is engaged
  useLayoutEffect(() => {
    if (!receptionOpen) return;
    handleAutoFollowContentGrowth();
  }, [
    receptionOpen,
    messages.length,
    isRunBusy,
    threadRunStatus,
    visibleConfirmations.length,
    visibleQueuedSteers.length,
    handleAutoFollowContentGrowth,
  ]);

  const virtualTotalSize = isVirtualized ? rowVirtualizer.getTotalSize() : 0;
  useLayoutEffect(() => {
    if (
      !receptionOpen ||
      !isVirtualized ||
      !autoFollowRef.current ||
      smoothScrollingToBottomRef.current
    ) {
      return;
    }
    scrollFeedToBottom('auto');
  }, [isVirtualized, receptionOpen, scrollFeedToBottom, virtualTotalSize]);

  // Keep active timeline indicator in sync when messages list updates while open
  useEffect(() => {
    if (!receptionOpen || pendingAutoScrollRafRef.current !== null) return;
    syncActiveTurnFromScroll();
  }, [messages.length, receptionOpen, syncActiveTurnFromScroll]);

  useEffect(() => {
    if (!canEditActiveCanvas) {
      headerRenameDoneRef.current = true;
      setHeaderRenaming(false);
      setMenuRenamingThreadId(null);
      setDeleteThreadTarget(null);
      setMoreMenuMsgId(null);
    }
  }, [canEditActiveCanvas]);

  const currentThreadDisplayTitle =
    currentThread?.role === 'reception_desk' && isDefaultReceptionTitle(currentThread.title)
      ? t.canvas.reception
      : currentThread?.title || t.canvas.reception;

  const canRenameCurrentThread = Boolean(
    canEditActiveCanvas && currentThread && currentThread.role !== 'reception_desk',
  );

  const commitHeaderThreadRename = async () => {
    if (headerRenameDoneRef.current) return;
    headerRenameDoneRef.current = true;
    const targetId = currentThread?.id;
    const clean = headerRenameText.trim();
    setHeaderRenaming(false);
    setHeaderRenameText('');
    if (!targetId || !clean || !canRenameCurrentThread) return;
    if (clean === currentThread?.title) return;
    await useCanvasStore.getState().renameThreadInActiveCanvas(targetId, clean);
  };

  const commitMenuThreadRename = async (threadId: string) => {
    const clean = menuRenameText.trim();
    setMenuRenamingThreadId(null);
    setMenuRenameText('');
    if (!clean || !canEditActiveCanvas) return;
    await renameThreadInActiveCanvas(threadId, clean);
  };

  const handleConfirmDeleteThread = async () => {
    if (!deleteThreadTarget || deletingThread) return;
    setDeletingThread(true);
    try {
      await deleteThreadInActiveCanvas(deleteThreadTarget.id);
      setDeleteThreadTarget(null);
    } finally {
      setDeletingThread(false);
    }
  };

  const handleClosePanel = useCallback(() => {
    setReceptionOpen(false);
  }, [setReceptionOpen]);

  const handleFocusCanvasNode = useCallback(
    (nodeId: string) => {
      pulseHighlightNode(nodeId);
      runWithoutTemporalHistory(() => {
        useCanvasStore.setState((s) => ({
          nodes: s.nodes.map((n) => ({ ...n, selected: n.id === nodeId })),
          graphMetaVersion: s.graphMetaVersion + 1,
        }));
      });
      requestViewportFocus({ nodeIds: [nodeId], highlight: true, ts: Date.now() });
    },
    [pulseHighlightNode, requestViewportFocus],
  );

  const handlePreviewCanvasNode = useCallback(
    (nodeId: string) => {
      handleFocusCanvasNode(nodeId);
      const nd = useCanvasStore.getState().nodes.find((n) => n.id === nodeId);
      if (nd && nd.type === 'mediaNode') {
        openFullscreenNode(nodeId);
      }
    },
    [handleFocusCanvasNode, openFullscreenNode],
  );

  const handleCopyText = useCallback(
    async (id: string, textToCopy: string) => {
      try {
        if (!navigator.clipboard?.writeText) {
          throw new Error('Clipboard unavailable');
        }
        await navigator.clipboard.writeText(textToCopy);
        setCopiedId(id);
        window.setTimeout(() => {
          setCopiedId((cur) => (cur === id ? null : cur));
        }, 1400);
      } catch {
        showToast('复制失败，请检查浏览器剪贴板权限', 'warning');
      }
    },
    [showToast],
  );

  const handleToggleReaction = useCallback((msgId: string, emoji: string) => {
    setReactionsByMsg((prev) => {
      const cur = prev[msgId] ?? [];
      const next = cur.includes(emoji) ? cur.filter((e) => e !== emoji) : [...cur, emoji];
      return { ...prev, [msgId]: next };
    });
    setReactionPickerMsgId(null);
  }, []);

  const handleToggleSummary = useCallback((msgId: string) => {
    setOpenThinkingIds((prev) => ({ ...prev, [msgId]: !prev[msgId] }));
  }, []);

  const handleToggleReactionPicker = useCallback((msgId: string) => {
    setReactionPickerMsgId((cur) => (cur === msgId ? null : msgId));
  }, []);

  const handleToggleMoreMenu = useCallback((msgId: string) => {
    setMoreMenuMsgId((cur) => (cur === msgId ? null : msgId));
  }, []);

  const handleCloseMoreMenu = useCallback(() => {
    setMoreMenuMsgId(null);
  }, []);

  const handleSaveAsTextNode = useCallback(
    (content: string) => {
      if (!useCanvasStore.getState().canEditActiveCanvas) {
        showToast('当前画布为只读浏览模式', 'warning');
        return;
      }
      const pos = findNonOverlappingPosition(
        resolveViewportFlowCenter(),
        useCanvasStore.getState().nodes,
      );
      addNode('text', pos, {
        title: '对话摘录',
        executionMode: 'manual',
        output: {
          text: content,
          active_version: 1,
          versions: [
            {
              version: 1,
              prompt: '从会话保存',
              created_at: new Date().toISOString(),
              text: content,
            },
          ],
        },
      });
    },
    [addNode, showToast],
  );

  const handleOpenSettings = useCallback(
    (sec: SettingsSection) => {
      if (!useCanvasStore.getState().canEditActiveCanvas) {
        showToast('当前画布为只读浏览模式', 'warning');
        return;
      }
      openSettingsModal(true, sec);
    },
    [openSettingsModal, showToast],
  );

  const handleRevertRun = async (runId: string) => {
    if (!useCanvasStore.getState().canEditActiveCanvas) {
      showToast('当前画布为只读浏览模式', 'warning');
      return;
    }
    const originCanvasId = useCanvasStore.getState().activeCanvasId || activeCanvasId;
    if (!originCanvasId || !runId || revertingRunId) return;
    if (isRunBusy) {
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
            : '没有可撤销的操作',
          'warning',
        );
        return;
      }
      markRunMessagesReverted(runId);
      showToast(
        skippedSummary
          ? `已撤销 ${res.reverted} 项操作；跳过 ${skippedList.length} 项（${skippedSummary}）`
          : `已撤销 ${res.reverted} 项操作`,
        skippedList.length > 0 ? 'warning' : 'success',
      );
    } catch (err) {
      if (useCanvasStore.getState().activeCanvasId !== originCanvasId) return;
      showToast(err instanceof Error ? err.message : '撤销失败', 'warning');
    } finally {
      setRevertingRunId(null);
    }
  };

  const handleApproveRun = async (
    runId: string,
    opts?: SelectiveApproveOptions,
  ) => {
    if (!useCanvasStore.getState().canEditActiveCanvas) {
      showToast('当前画布为只读浏览模式', 'warning');
      return;
    }
    const originCanvasId = useCanvasStore.getState().activeCanvasId || activeCanvasId;
    if (!originCanvasId || !runId || approvingRunId === runId || rejectingRunId === runId) return;
    if (opts?.approvedTaskIds && opts.approvedTaskIds.length === 0) {
      await handleRejectRun(runId);
      return;
    }
    const targetTid = resolveThreadIdForRun(
      runId,
      currentThread?.id ?? activeThreadId ?? receptionThread?.id,
    );
    setApprovingRunId(runId);
    try {
      await flushPendingNodeMutations();
      if (useCanvasStore.getState().activeCanvasId !== originCanvasId) return;
      const res = await approveRunGenerationsApi(originCanvasId, runId, opts);
      if (useCanvasStore.getState().activeCanvasId !== originCanvasId) return;
      const rt = useRuntimeStore.getState();
      rt.setWaitingApprovalMinimized(false);
      for (const tk of rt.taskBoard) {
        if (tk.runId === runId && tk.awaitingApproval) {
          rt.updateTaskBoardItem(tk.id, { awaitingApproval: false });
        }
      }
      const nextStatus = res?.status === 'running' ? 'running' : 'waiting_generation';
      setActiveRun(runId, nextStatus, targetTid);
      if (nextStatus === 'running' && targetTid) {
        startThreadStreaming(targetTid, runId);
      }
      rt.setComposerBanner({
        kind: 'delivered',
        agentText:
          opts?.skippedTaskIds && opts.skippedTaskIds.length > 0
            ? `已批准 ${opts.approvedTaskIds?.length ?? 0} 项生成，跳过 ${opts.skippedTaskIds.length} 项`
            : '已确认，继续生成...',
      });
    } catch (err) {
      if (useCanvasStore.getState().activeCanvasId !== originCanvasId) return;
      showToast(err instanceof Error ? err.message : '确认继续生成失败', 'warning');
    } finally {
      setApprovingRunId((cur) => (cur === runId ? null : cur));
    }
  };

  const handleRejectRun = async (runId: string) => {
    if (!useCanvasStore.getState().canEditActiveCanvas) {
      showToast('当前画布为只读浏览模式', 'warning');
      return;
    }
    const originCanvasId = useCanvasStore.getState().activeCanvasId || activeCanvasId;
    if (!originCanvasId || !runId || rejectingRunId === runId || approvingRunId === runId) return;
    const targetTid = resolveThreadIdForRun(
      runId,
      currentThread?.id ?? activeThreadId ?? receptionThread?.id,
    );
    setRejectingRunId(runId);
    try {
      await flushPendingNodeMutations();
      if (useCanvasStore.getState().activeCanvasId !== originCanvasId) return;
      await rejectRunGenerationsApi(originCanvasId, runId);
      if (useCanvasStore.getState().activeCanvasId !== originCanvasId) return;
      const rt = useRuntimeStore.getState();
      rt.setWaitingApprovalMinimized(false);
      for (const tk of rt.taskBoard) {
        if (tk.runId === runId && tk.awaitingApproval) {
          rt.updateTaskBoardItem(tk.id, { awaitingApproval: false });
        }
      }
      setActiveRun(runId, 'running', targetTid);
      if (targetTid) {
        startThreadStreaming(targetTid, runId);
      }
      rt.setComposerBanner({
        kind: 'delivered',
        agentText: '已跳过本轮媒体生成，Agent 正在整理说明…',
      });
      showToast('已跳过本轮媒体生成，保留画布规划节点', 'info');
    } catch (err) {
      if (useCanvasStore.getState().activeCanvasId !== originCanvasId) return;
      showToast(err instanceof Error ? err.message : '跳过生成失败', 'warning');
    } finally {
      setRejectingRunId((cur) => (cur === runId ? null : cur));
    }
  };

  const handleConfirmRequest = async (runId: string, requestId: string, approve: boolean) => {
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

  const handleCompactThread = async () => {
    if (!useCanvasStore.getState().canEditActiveCanvas) {
      showToast('当前画布为只读浏览模式', 'warning');
      return;
    }
    const originCanvasId = useCanvasStore.getState().activeCanvasId || activeCanvasId;
    if (!originCanvasId || !currentThread || compactingThread || isRunBusy) return;
    const tid = currentThread.id;
    setCompactingThread(true);
    try {
      const prefAgentModel = usePreferencesStore.getState().agentModel;
      const curProvider = useRuntimeStore.getState().providerStatus;
      let effectiveAgentModel: string | undefined = prefAgentModel;
      if (curProvider.loaded && !isAgentProviderConfigured(prefAgentModel, curProvider)) {
        if (curProvider.arkEnabled && !curProvider.deepseekEnabled) {
          effectiveAgentModel = 'volcengine:doubao-seed-evolving';
        } else if (curProvider.deepseekEnabled) {
          effectiveAgentModel = 'deepseek:deepseek-flash';
        }
      }
      const res = await compactThreadMemoryApi(originCanvasId, tid, effectiveAgentModel);
      if (useCanvasStore.getState().activeCanvasId !== originCanvasId) return;
      const freshPrev = useRuntimeStore.getState().threadContextUsage[tid];
      const nextCompactedCount =
        typeof res.compacted_count === 'number'
          ? res.compacted_count
          : (freshPrev?.compacted_count ?? 0) + (res.compacted ? 1 : 0);
      const resolvedSysTokens = res.system_tokens ?? freshPrev?.system_tokens;
      const resolvedToolsTokens = res.tools_tokens ?? freshPrev?.tools_tokens;
      const hasSysOrTools =
        resolvedSysTokens !== undefined || resolvedToolsTokens !== undefined;
      const nextMsgTokens =
        typeof res.message_tokens === 'number' && res.message_tokens > 0
          ? Math.max(
              res.message_tokens,
              hasSysOrTools
                ? res.after_tokens - (resolvedSysTokens ?? 0) - (resolvedToolsTokens ?? 0)
                : 0,
            )
          : hasSysOrTools
            ? Math.max(
                0,
                res.after_tokens - (resolvedSysTokens ?? 0) - (resolvedToolsTokens ?? 0),
              )
            : (res.message_tokens ?? freshPrev?.message_tokens);
      const resolvedSummary =
        res.summary || res.summary_preview || freshPrev?.summary_preview;

      setThreadContextUsage(tid, {
        tokens: res.after_tokens,
        limit_tokens: res.limit_tokens ?? freshPrev?.limit_tokens ?? DEFAULT_LIMIT_TOKENS,
        precompact_tokens:
          res.precompact_tokens ?? freshPrev?.precompact_tokens ?? DEFAULT_PRECOMPACT_TOKENS,
        context_window: res.context_window ?? freshPrev?.context_window ?? DEFAULT_CONTEXT_WINDOW,
        cache_hit_rate: freshPrev?.cache_hit_rate ?? null,
        compacted_count: nextCompactedCount,
        ...(resolvedSysTokens !== undefined ? { system_tokens: resolvedSysTokens } : {}),
        ...(resolvedToolsTokens !== undefined ? { tools_tokens: resolvedToolsTokens } : {}),
        ...(nextMsgTokens !== undefined ? { message_tokens: nextMsgTokens } : {}),
        ...(resolvedSummary ? { summary_preview: resolvedSummary } : {}),
      });
      if (res.compacted) {
        showToast(
          `已压缩整理会话记忆：${formatTokens(res.before_tokens)} → ${formatTokens(res.after_tokens)}`,
          'success',
        );
      } else {
        showToast('当前会话上下文仍很精简，暂无需压缩', 'info');
      }
      setThreadMenuOpen(false);
    } catch (err) {
      if (useCanvasStore.getState().activeCanvasId !== originCanvasId) return;
      showToast(err instanceof Error ? err.message : '压缩整理记忆失败', 'warning');
    } finally {
      setCompactingThread(false);
    }
  };

  const handleDeleteSteerInternal = async (
    steer: QueuedSteerItem,
    restoreToInput: boolean,
  ) => {
    if (!useCanvasStore.getState().canEditActiveCanvas) {
      showToast('当前画布为只读浏览模式', 'warning');
      return;
    }
    if (busySteerId) return;
    const originCanvasId = useCanvasStore.getState().activeCanvasId || activeCanvasId;
    const targetRunId =
      steer.runId ||
      (threadRunId && threadRunId !== 'pending' ? threadRunId : null) ||
      latestThreadRunId;
    const targetTid = steer.threadId ?? currentThread?.id ?? null;

    const findMatchingSteerBubble = () => {
      const rtSnap = useRuntimeStore.getState();
      const threadMessages = targetTid ? (rtSnap.messagesByThread[targetTid] ?? []) : [];
      const exactSteerBubble = threadMessages.find((m) => m.id === steer.id);
      if (exactSteerBubble) return exactSteerBubble;
      const cleanSteerContent = steer.content.trim();
      const hasExplicitSteerStyleIds = Boolean(
        steer.styleCardIds && steer.styleCardIds.length > 0,
      );
      const targetStyleSig = (steer.styleCardIds ?? []).join(',');
      for (let i = 0; i < threadMessages.length; i += 1) {
        const cand = threadMessages[i];
        if (
          isOptimisticUserMessage(cand) &&
          cand.content.trim() === cleanSteerContent &&
          (cand.styleCardIds ?? []).join(',') === targetStyleSig
        ) {
          return cand;
        }
      }
      if (!hasExplicitSteerStyleIds) {
        for (let i = 0; i < threadMessages.length; i += 1) {
          const cand = threadMessages[i];
          if (
            isOptimisticUserMessage(cand) &&
            cand.content.trim() === cleanSteerContent
          ) {
            return cand;
          }
        }
      }
      return undefined;
    };

    // Snapshot the steer's message bubble BEFORE `await deleteQueuedSteerApi(...)`, because
    // the backend publishes `run.steer.removed` over SSE before returning HTTP 200, which
    // immediately removes the bubble from `messagesByThread[targetTid]` while the fetch is in flight.
    const preDeleteBubble = findMatchingSteerBubble();

    setBusySteerId(steer.id);
    try {
      if (originCanvasId && targetRunId && !steer.id.startsWith('steer_')) {
        await deleteQueuedSteerApi(originCanvasId, targetRunId, steer.id);
      }
      if (originCanvasId && useCanvasStore.getState().activeCanvasId !== originCanvasId) return;
      const matchedSteerBubble = preDeleteBubble ?? findMatchingSteerBubble();
      const effectiveStyleCardIds = steer.styleCardIds ?? matchedSteerBubble?.styleCardIds;
      removeQueuedSteer(steer.id, {
        threadId: targetTid,
        content: steer.content,
        ...(effectiveStyleCardIds && effectiveStyleCardIds.length > 0
          ? { styleCardIds: effectiveStyleCardIds }
          : {}),
      });
      if (restoreToInput) {
        const rtState = useRuntimeStore.getState();
        const prevDraft = rtState.composerDraft;
        if (steer.content.trim()) {
          rtState.setComposerDraft(
            prevDraft.trim() ? `${prevDraft.trim()}\n${steer.content}` : steer.content,
          );
        }
        const candidateNodeIds = [
          ...(matchedSteerBubble?.selectedNodeIds ?? []),
          ...(matchedSteerBubble?.attachments ?? [])
            .map((att) => att.node_id)
            .filter((nid): nid is string => Boolean(nid)),
        ];
        if (candidateNodeIds.length > 0) {
          const liveNodeIds = new Set(useCanvasStore.getState().nodes.map((n) => n.id));
          const validRestoredNodeIds = Array.from(
            new Set(
              candidateNodeIds
                .map((nid) => nid.trim())
                .filter((nid) => Boolean(nid) && liveNodeIds.has(nid)),
            ),
          );
          if (validRestoredNodeIds.length > 0) {
            rtState.addComposerRefNodes(validRestoredNodeIds);
          }
        }
        if (matchedSteerBubble?.characterIds && matchedSteerBubble.characterIds.length > 0) {
          composerBridgeRef.current?.addComposerCharacterIds(matchedSteerBubble.characterIds);
        }
        if (matchedSteerBubble?.pointAnchor) {
          rtState.setPointAnchor(matchedSteerBubble.pointAnchor);
        }
        const restoredStyleRefs: SelectedStyleRef[] =
          steer.styleRefs && steer.styleRefs.length > 0
            ? steer.styleRefs
            : matchedSteerBubble?.styleRefs && matchedSteerBubble.styleRefs.length > 0
              ? matchedSteerBubble.styleRefs
              : buildFallbackStyleRefs(
                  steer.styleCardIds ?? matchedSteerBubble?.styleCardIds,
                  steer.styleTitles ?? matchedSteerBubble?.styleTitles,
                );
        if (restoredStyleRefs.length > 0) {
          const combinedStyleRefs = [...rtState.composerStyleRefs, ...restoredStyleRefs];
          const distinctStyleIds = new Set<string>();
          for (const ref of combinedStyleRefs) {
            const sid = (ref?.style_id || '').trim();
            if (sid) distinctStyleIds.add(sid);
          }
          rtState.setComposerStyleRefs(combinedStyleRefs);
          if (distinctStyleIds.size > 3) {
            showToast('最多同时关联 3 张风格/体裁参考卡，已保留前 3 张', 'info');
          }
        }
        composerBridgeRef.current?.focusTextarea();
      }
    } catch (err) {
      if (originCanvasId && useCanvasStore.getState().activeCanvasId !== originCanvasId) return;
      const errMsg = err instanceof Error ? err.message : '移除排队插话失败';
      const isAlreadyConsumed =
        errMsg.includes('409') ||
        errMsg.includes('已被处理') ||
        errMsg.includes('不存在') ||
        errMsg.includes('Run not found');
      if (isAlreadyConsumed) {
        removeQueuedSteer(steer.id, { keepMessageBubble: true });
        showToast('该插话已被 Agent 接收处理', 'info');
      } else {
        showToast(errMsg, 'warning');
      }
    } finally {
      setBusySteerId((cur) => (cur === steer.id ? null : cur));
    }
  };

  const handleRecallSteer = (steer: QueuedSteerItem) => {
    void handleDeleteSteerInternal(steer, true);
  };

  const handleRemoveSteer = (steer: QueuedSteerItem) => {
    void handleDeleteSteerInternal(steer, false);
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
        handleFocusCanvasNode(targetId);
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
        await downloadBatchZipApi({ node_ids: act.nodeIds ?? [] });
        showToast('已开始打包下载素材', 'success');
      } catch (err) {
        showToast(err instanceof Error ? err.message : '打包下载失败', 'warning');
      } finally {
        setDownloadingActionKey(null);
      }
    }
  };

  const pendingLaunchByThreadRef = useRef<Map<string, string>>(new Map());
  const cancelledLaunchIdsRef = useRef<Set<string>>(new Set());
  const sendPromptRef = useRef<
    (
      rawText: string,
      explicitNodeIds?: string[],
      bypassByok?: boolean,
      fromComposer?: boolean,
      retryOpts?: SendPromptOptions,
    ) => Promise<boolean>
  >(async () => false);

  const sendPrompt = async (
    rawText: string,
    explicitNodeIds?: string[],
    bypassByok = false,
    fromComposer = false,
    retryOpts?: SendPromptOptions,
  ): Promise<boolean> => {
    if (!useCanvasStore.getState().canEditActiveCanvas) {
      showToast('当前画布为只读浏览模式', 'warning');
      return false;
    }
    const bridge = composerBridgeRef.current;
    if (bridge?.getAwaitingSendUploads()) return false;
    bridge?.stopDictation({ discardPending: true });

    const pendingComposerFiles = fromComposer && bridge ? [...bridge.getAttachedFiles()] : [];
    if (pendingComposerFiles.some((f) => f.status === 'error')) {
      showToast('有附件上传失败，请点击缩略图重试或移除后再发送', 'warning');
      return false;
    }

    const firstFileName =
      pendingComposerFiles[0]?.file.name ?? retryOpts?.attachments?.[0]?.name ?? '';
    let text =
      rawText.trim() ||
      (firstFileName
        ? `基于参考素材「${firstFileName}」进行画布分析与创作`
        : '');
    const originCanvasId = useCanvasStore.getState().activeCanvasId || activeCanvasId;
    const originComposerThreadId = currentThread?.id ?? receptionThread?.id ?? '';
    if (!text || !originCanvasId) return false;

    const baseNodeIds =
      explicitNodeIds ??
      bridge?.getEffectiveRefIds() ??
      Array.from(new Set(useRuntimeStore.getState().composerRefNodeIds));
    const rawAmbientSelectedIds =
      retryOpts?.focusedNodeIds !== undefined
        ? retryOpts.focusedNodeIds
        : explicitNodeIds !== undefined
          ? EMPTY_STR_ARR
          : (bridge?.getAmbientSelectedIds() ??
            (() => {
              const rt = useRuntimeStore.getState();
              const excludedSet = new Set(rt.excludedSelectedIds);
              const explicitSet = new Set(rt.composerRefNodeIds);
              const sel: string[] = [];
              for (const n of useCanvasStore.getState().nodes) {
                if (
                  !n.hidden &&
                  n.selected &&
                  n.type === 'mediaNode' &&
                  !excludedSet.has(n.id) &&
                  !explicitSet.has(n.id)
                ) {
                  sel.push(n.id);
                }
              }
              return sel;
            })());
    const submittedAnchor =
      retryOpts?.pointAnchor !== undefined
        ? retryOpts.pointAnchor
        : fromComposer
          ? useRuntimeStore.getState().pointAnchor
          : null;
    const submittedAnnotations =
      retryOpts?.rawAnnotations && retryOpts.rawAnnotations.length > 0
        ? retryOpts.rawAnnotations
        : undefined;
    const submittedCommentIds =
      retryOpts?.commentIds && retryOpts.commentIds.length > 0
        ? retryOpts.commentIds
        : undefined;
    const cvsForChars = useCanvasStore.getState();
    const latestCharacterCards = mergeActiveCharacterCards(
      cvsForChars.folderCharacterCards,
      cvsForChars.canvasCharacterCards,
    );
    const resolvedCharacterIds = resolvePromptCharacterIds(
      text,
      latestCharacterCards,
      fromComposer && bridge ? bridge.getComposerCharacterIds() : [],
      retryOpts?.characterIds,
    );
    const submittedStyleRefs: SelectedStyleRef[] =
      retryOpts?.styleRefs && retryOpts.styleRefs.length > 0
        ? retryOpts.styleRefs
        : !retryOpts?.styleCardIds && fromComposer
          ? [...useRuntimeStore.getState().composerStyleRefs]
          : [];
    const submittedStyleCardIds: string[] =
      submittedStyleRefs.length > 0
        ? submittedStyleRefs.map((r) => r.style_id)
        : retryOpts?.styleCardIds && retryOpts.styleCardIds.length > 0
          ? retryOpts.styleCardIds.slice(0, 3)
          : [];
    const submittedStyleTitles: string[] =
      submittedStyleRefs.length > 0
        ? submittedStyleRefs.map((r) => r.title)
        : retryOpts?.styleTitles && retryOpts.styleTitles.length > 0
          ? retryOpts.styleTitles.slice(0, 3)
          : [];

    const curProvider = useRuntimeStore.getState().providerStatus;
    const curAgentModel = usePreferencesStore.getState().agentModel;
    if (
      !bypassByok &&
      curProvider.loaded &&
      !isAgentProviderConfigured(curAgentModel, curProvider)
    ) {
      useRuntimeStore
        .getState()
        .setPendingByokAction(() =>
          sendPromptRef.current(rawText, explicitNodeIds, true, fromComposer, {
            ...retryOpts,
            ...(submittedStyleRefs.length > 0 ? { styleRefs: submittedStyleRefs } : {}),
            ...(submittedStyleCardIds.length > 0
              ? { styleCardIds: submittedStyleCardIds }
              : {}),
            ...(submittedStyleTitles.length > 0
              ? { styleTitles: submittedStyleTitles }
              : {}),
          }).then(() => undefined),
        );
      showToast(
        isVolcengineAgentModel(curAgentModel)
          ? '请先在设置中配置火山方舟 API Key，保存后将自动发送你的指令'
          : '请先在设置中配置 DeepSeek API Key，保存后将自动发送你的指令',
        'info',
      );
      openSettingsModal(true, 'providers');
      return false;
    }

    // Resolve uploaded assets: zero upload wait if already 'done'; await existing in-flight promises otherwise
    const resolvedAssets: {
      item: AttachedComposerFile;
      asset: UploadedAssetPayload;
    }[] = [];

    if (pendingComposerFiles.length > 0 && bridge) {
      const needsWait = pendingComposerFiles.some((f) => !f.uploadedAsset);
      if (needsWait) {
        bridge.setAwaitingSendUploads(true);
      }
      try {
        const results = await Promise.all(
          pendingComposerFiles.map(async (item) => {
            if (item.uploadedAsset) {
              return { item, asset: item.uploadedAsset };
            }
            const uploaded = await bridge.startSingleFileUpload(item.id, item.file);
            return uploaded ? { item, asset: uploaded } : null;
          }),
        );
        if (useCanvasStore.getState().activeCanvasId !== originCanvasId) {
          return false;
        }
        const currentAttachedIds = new Set(bridge.getAttachedFiles().map((f) => f.id));
        const survivingResults = results.filter((_, idx) =>
          currentAttachedIds.has(pendingComposerFiles[idx].id),
        );
        if (survivingResults.some((r) => r === null)) {
          showToast('部分素材上传失败，请点击重试后再发送', 'warning');
          return false;
        }
        for (const r of survivingResults) {
          if (r) resolvedAssets.push(r);
        }
        if (
          resolvedAssets.length === 0 &&
          !rawText.trim() &&
          !(retryOpts?.attachments && retryOpts.attachments.length > 0)
        ) {
          return false;
        }
        if (!rawText.trim() && resolvedAssets.length > 0) {
          text = `基于参考素材「${resolvedAssets[0].item.file.name}」进行画布分析与创作`;
        }
      } finally {
        if (needsWait) {
          bridge.setAwaitingSendUploads(false);
        }
      }
    }

    if (useCanvasStore.getState().activeCanvasId !== originCanvasId) {
      return false;
    }

    const uploadedNodeIds: string[] = [];
    const wireAttachments: Record<string, unknown>[] = [];
    if (retryOpts?.attachments && retryOpts.attachments.length > 0) {
      for (const att of retryOpts.attachments) {
        wireAttachments.push({ ...att });
      }
    }
    if (resolvedAssets.length > 0) {
      const basePos = submittedAnchor ?? resolveViewportFlowCenter();
      resolvedAssets.forEach(({ item, asset }, idx) => {
        const curNodes = useCanvasStore.getState().nodes;
        const pos = findNonOverlappingPosition(basePos, curNodes, idx);
        const cleanTitle =
          item.file.name.replace(/\.[^.]+$/, '').slice(0, 28) || '上传素材';
        const rawSrvMedia = (asset.media_type || '').trim().toLowerCase();
        const resolvedModality: NodeModality =
          rawSrvMedia === 'image' ||
          rawSrvMedia === 'video' ||
          rawSrvMedia === 'audio' ||
          rawSrvMedia === 'text'
            ? rawSrvMedia
            : item.modality;
        const fallbackMime =
          resolvedModality === 'video'
            ? 'video/mp4'
            : resolvedModality === 'audio'
              ? 'audio/mpeg'
              : resolvedModality === 'text'
                ? 'text/markdown'
                : 'image/png';
        const resolvedMime = item.file.type || fallbackMime;
        const uploadedOutput = buildUploadedNodeOutput(asset, {
          file: item.file,
          mimeType: resolvedMime,
          prompt: `上传素材: ${item.file.name}`,
        });
        const nid = addNode(resolvedModality, pos, {
          title: cleanTitle,
          executionMode: 'manual',
          params: { is_uploaded: true, source: 'upload' },
          output: uploadedOutput,
        });
        if (!nid) return;
        setNodeRuntime(nid, { status: 'done', progress: 100 });
        uploadedNodeIds.push(nid);
        wireAttachments.push({
          id: asset.id,
          name: item.file.name,
          url: asset.url,
          thumbnail_url: asset.thumbnail_url || asset.url,
          mime_type: resolvedMime,
          media_type: resolvedModality,
          node_id: nid,
        });
      });

      const sentIds = new Set(resolvedAssets.map((r) => r.item.id));
      bridge?.consumeUploadedFiles(sentIds);
    }

    const boundNodeIds = Array.from(new Set([...baseNodeIds, ...uploadedNodeIds]));
    const boundSet = new Set(boundNodeIds);
    const ambientFocusedIds = rawAmbientSelectedIds.filter((id) => !boundSet.has(id));

    if (fromComposer) {
      const liveComposerThreadId = useRuntimeStore.getState().activeComposerThreadId;
      if (!originComposerThreadId || !liveComposerThreadId || liveComposerThreadId === originComposerThreadId) {
        bridge?.resetAfterComposerSend();
        if (submittedStyleRefs.length > 0) {
          useRuntimeStore.getState().clearComposerStyleRefs();
        }
      } else {
        useRuntimeStore.getState().clearComposerDraftForThread(originComposerThreadId);
      }
    }
    scrollFeedToBottom('auto');

    const targetThreadId = originComposerThreadId || currentThread?.id || receptionThread?.id || '';
    const launchId = `launch_${Date.now()}_${Math.random().toString(36).slice(2, 8)}`;
    const launchKey = targetThreadId || '__default__';
    pendingLaunchByThreadRef.current.set(launchKey, launchId);
    useRuntimeStore.getState().clearPendingLaunchCancelled(launchKey);

    useRuntimeStore.getState().setLastSubmittedPrompt({
      text,
      selectedNodeIds: boundNodeIds,
      ...(ambientFocusedIds.length > 0 ? { focusedNodeIds: ambientFocusedIds } : {}),
      pointAnchor: submittedAnchor ?? undefined,
      characterIds: resolvedCharacterIds.length > 0 ? resolvedCharacterIds : undefined,
      ...(submittedStyleRefs.length > 0 ? { styleRefs: submittedStyleRefs } : {}),
      ...(submittedStyleCardIds.length > 0 ? { styleCardIds: submittedStyleCardIds } : {}),
      ...(submittedStyleTitles.length > 0 ? { styleTitles: submittedStyleTitles } : {}),
      ...(submittedCommentIds ? { commentIds: submittedCommentIds } : {}),
      ...(submittedAnnotations ? { rawAnnotations: submittedAnnotations } : {}),
      ...(wireAttachments.length > 0
        ? { attachments: wireAttachments as unknown as MessageAttachmentItem[] }
        : {}),
    });
    useRuntimeStore.getState().dismissFloatingAgentCard();

    const rtBeforeSend = useRuntimeStore.getState();
    const existingRunState = targetThreadId
      ? rtBeforeSend.activeRunsByThread[targetThreadId]
      : undefined;
    const hadExistingRun = Boolean(
      isRunBusy ||
        (targetThreadId &&
          (useChatStreamStore.getState().streamingByThread[targetThreadId] ||
            (existingRunState?.status &&
              existingRunState.status !== 'completed' &&
              existingRunState.status !== 'failed' &&
              existingRunState.status !== 'cancelled' &&
              existingRunState.status !== 'stopped'))),
    );

    const tempMsgId = `msg_${Date.now()}`;
    const wasWaitingApproval = Boolean(
      targetThreadId &&
        existingRunState?.status === 'waiting_approval' &&
        existingRunState.runId,
    );
    const approvalReplaceRunId = wasWaitingApproval ? existingRunState!.runId : null;
    const prevApprovalNote = wasWaitingApproval ? existingRunState?.approvalPlanNote : undefined;
    const prevBanner = wasWaitingApproval ? rtBeforeSend.composerBanner : null;
    const prevStreamSnap =
      wasWaitingApproval && targetThreadId
        ? useChatStreamStore.getState().streamingByThread[targetThreadId]
        : undefined;
    const optimisticRepId = `msg_rep_${tempMsgId}`.slice(0, 64);

    const syncRuntimeSnapshotSilently = () => {
      void fetchCanvasRuntimeSnapshot(originCanvasId)
        .then((snap) => {
          if (useCanvasStore.getState().activeCanvasId === originCanvasId) {
            useRuntimeStore
              .getState()
              .hydrateFromSnapshot(snap, undefined, { preserveTransientUi: true });
          }
        })
        .catch(() => {});
    };

    const rollbackOptimisticApprovalReplace = (tid: string) => {
      if (!wasWaitingApproval || !tid) return;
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
      if (wasWaitingApproval && approvalReplaceRunId) {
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
        content: text,
        isOptimistic: true,
        selectedNodeIds: boundNodeIds,
        focusedNodeIds: ambientFocusedIds.length > 0 ? ambientFocusedIds : undefined,
        attachments:
          wireAttachments.length > 0
            ? (wireAttachments as unknown as MessageAttachmentItem[])
            : undefined,
        ...(submittedAnchor ? { pointAnchor: submittedAnchor } : {}),
        ...(submittedAnnotations
          ? {
              rawAnnotations: submittedAnnotations,
              annotationCount: submittedAnnotations.length,
            }
          : {}),
        ...(submittedCommentIds ? { commentIds: submittedCommentIds } : {}),
        ...(resolvedCharacterIds.length > 0 ? { characterIds: resolvedCharacterIds } : {}),
        ...(submittedStyleRefs.length > 0 ? { styleRefs: submittedStyleRefs } : {}),
        ...(submittedStyleCardIds.length > 0 ? { styleCardIds: submittedStyleCardIds } : {}),
        ...(submittedStyleTitles.length > 0 ? { styleTitles: submittedStyleTitles } : {}),
        createdAt: new Date().toISOString(),
      });
      if (wasWaitingApproval && approvalReplaceRunId) {
        const curBanner = useRuntimeStore.getState().composerBanner;
        if (
          curBanner?.kind === 'waiting_approval' &&
          (!curBanner.runId || curBanner.runId === approvalReplaceRunId)
        ) {
          useRuntimeStore.getState().setComposerBanner(null);
        }
        setActiveRun(approvalReplaceRunId, 'running', targetThreadId);
        startThreadStreaming(targetThreadId, approvalReplaceRunId, {
          resetForNewTurn: true,
        });
      } else if (!hadExistingRun) {
        startThreadStreaming(targetThreadId, 'pending');
      }
    }

    placeAgentCursorForSend({
      pointAnchor: submittedAnchor,
      nodeIds: boundNodeIds.length > 0 ? boundNodeIds : ambientFocusedIds,
      fallbackPos: resolveViewportFlowCenter(),
    });

    setInFlightSendCount((c) => c + 1);
    try {
      await flushPendingNodeMutations();
      const rtPreFlight = useRuntimeStore.getState();
      if (
        useCanvasStore.getState().activeCanvasId !== originCanvasId ||
        cancelledLaunchIdsRef.current.has(launchId) ||
        rtPreFlight.isPendingLaunchCancelled(launchKey, launchId)
      ) {
        if (useCanvasStore.getState().activeCanvasId === originCanvasId && targetThreadId) {
          useRuntimeStore.getState().removeThreadMessage(targetThreadId, tempMsgId);
          if (wasWaitingApproval) {
            rollbackOptimisticApprovalReplace(targetThreadId);
          } else if (!hadExistingRun) {
            clearThreadStreaming(targetThreadId, 'pending');
          }
        }
        return false;
      }
      const viewportRect = resolveViewportFlowRect();
      const effectiveGenMode = resolveEffectiveGenerationMode(
        useCanvasStore.getState().canvasSettings.generation_mode,
        useAuthStore.getState().user?.preferences?.generation_mode,
        usePreferencesStore.getState().generationMode,
      );
      const res = await triggerReceptionRun(originCanvasId, text, {
        threadId: targetThreadId || undefined,
        selectedNodeIds: boundNodeIds,
        focusedNodeIds: ambientFocusedIds,
        attachments: wireAttachments,
        generationMode: effectiveGenMode,
        pointAnchor: submittedAnchor,
        ...(submittedAnnotations ? { annotations: submittedAnnotations } : {}),
        ...(submittedCommentIds ? { commentIds: submittedCommentIds } : {}),
        ...(viewportRect ? { viewportRect } : {}),
        ...(resolvedCharacterIds.length > 0 ? { characterIds: resolvedCharacterIds } : {}),
        ...(submittedStyleCardIds.length > 0 ? { styleCardIds: submittedStyleCardIds } : {}),
      });
      const resolvedTid = res.thread_id || targetThreadId;
      const rtNow = useRuntimeStore.getState();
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
      if (res.thread_title && res.thread_id) {
        updateThreadTitle(res.thread_id, res.thread_title);
      }
      if (res.message_id && resolvedTid) {
        reconcileUserMessageId(resolvedTid, tempMsgId, res.message_id);
      }
      if (res.status === 'queued') {
        if (wasWaitingApproval) {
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
        } else if (!hadExistingRun) {
          if (targetThreadId) clearThreadStreaming(targetThreadId, 'pending');
          if (resolvedTid && resolvedTid !== targetThreadId) {
            clearThreadStreaming(resolvedTid, 'pending');
          }
        }
        showToast('已排队，将在下一步处理你的插话', 'info');
      } else {
        setActiveRun(res.run_id, res.status, resolvedTid || undefined);
        if (resolvedTid) {
          startThreadStreaming(resolvedTid, res.run_id);
        }
      }
      return true;
    } catch (err) {
      if (useCanvasStore.getState().activeCanvasId !== originCanvasId) return false;
      const msg = err instanceof Error ? err.message : '发送失败，请检查配置后重试';
      if (targetThreadId) {
        if (wasWaitingApproval) {
          rollbackOptimisticApprovalReplace(targetThreadId);
        } else if (!hadExistingRun) {
          clearThreadStreaming(targetThreadId, 'pending');
        }
      }
      useRuntimeStore.getState().setComposerBanner({ kind: 'error', text: msg });
      if (targetThreadId) {
        appendThreadMessage(targetThreadId, {
          id: `msg_err_${Date.now()}`,
          role: 'assistant',
          isError: true,
          content: msg,
          createdAt: new Date().toISOString(),
        });
      }
      return false;
    } finally {
      setInFlightSendCount((c) => Math.max(0, c - 1));
      cancelledLaunchIdsRef.current.delete(launchId);
      if (pendingLaunchByThreadRef.current.get(launchKey) === launchId) {
        pendingLaunchByThreadRef.current.delete(launchKey);
      }
    }
  };

  const handleStopActiveRun = async () => {
    if (!useCanvasStore.getState().canEditActiveCanvas) {
      showToast('当前画布为只读浏览模式', 'warning');
      return;
    }
    const originCanvasId = useCanvasStore.getState().activeCanvasId || activeCanvasId;
    const targetTid = currentThread?.id;
    const targetRid = threadRunId && threadRunId !== 'pending' ? threadRunId : null;
    const rt = useRuntimeStore.getState();
    const launchKey = targetTid || '__default__';
    const pendingLaunchId = pendingLaunchByThreadRef.current.get(launchKey);
    if (pendingLaunchId) {
      cancelledLaunchIdsRef.current.add(pendingLaunchId);
      rt.markPendingLaunchCancelled(launchKey, pendingLaunchId);
    } else {
      rt.markPendingLaunchCancelled(launchKey);
    }
    if (targetTid) {
      rt.clearThreadStreaming(targetTid);
      rt.clearQueuedSteers(targetTid);
      if (targetRid) {
        rt.appendThreadMessage(targetTid, {
          id: `msg_stop_${targetRid}`,
          role: 'system_stopped',
          content: '你已停止本次回复',
          runId: targetRid,
          createdAt: new Date().toISOString(),
        });
      }
    }
    rt.clearActiveRunAnnotations(
      targetRid || undefined,
      targetTid && targetTid !== '__default__' ? targetTid : undefined,
    );
    rt.setAgentCursor(null);
    setActiveRun(targetRid, 'cancelled', targetTid);
    if (!originCanvasId || !targetRid) return;
    const stopRes = await stopReceptionRunApi(originCanvasId, targetRid).catch(() => null);
    if (useCanvasStore.getState().activeCanvasId !== originCanvasId) return;
    const landingCount = Number(stopRes?.landing_count ?? 0);
    if (landingCount > 0) {
      const rtAfter = useRuntimeStore.getState();
      if (targetTid) {
        rtAfter.appendThreadMessage(targetTid, {
          id: `msg_stop_${targetRid}`,
          role: 'system_stopped',
          content: `你已停止本次回复（${landingCount} 项已发起的生成将收尾落盘，不再执行后续步骤）`,
          runId: targetRid,
          createdAt: new Date().toISOString(),
        });
      }
      const notice = `已停止后续任务；已有 ${landingCount} 项已向模型发起的生成无法撤回，生成完成后将自动保留到对应节点`;
      rtAfter.setComposerBanner({
        kind: 'delivered',
        agentText: notice,
      });
    }
  };

  sendPromptRef.current = sendPrompt;

  const handleRevertRunRef = useRef(handleRevertRun);
  handleRevertRunRef.current = handleRevertRun;

  const handleClientActionRef = useRef(handleClientAction);
  handleClientActionRef.current = handleClientAction;

  const handleCardSendPrompt = useCallback(
    async (
      promptText: string,
      explicitNodeIds?: string[],
      opts?: SendPromptOptions,
    ): Promise<boolean> => {
      if (!useCanvasStore.getState().canEditActiveCanvas) {
        showToast('当前画布为只读浏览模式', 'warning');
        return false;
      }
      return await sendPromptRef.current(promptText, explicitNodeIds, false, false, opts);
    },
    [showToast],
  );

  const handleCardRevertRun = useCallback(
    (rid: string) => {
      if (!useCanvasStore.getState().canEditActiveCanvas) {
        showToast('当前画布为只读浏览模式', 'warning');
        return;
      }
      void handleRevertRunRef.current(rid);
    },
    [showToast],
  );

  const handleCardClientAction = useCallback((act: AgentClientAction, key: string) => {
    void handleClientActionRef.current(act, key);
  }, []);

  const handleApproveRunRef = useRef(handleApproveRun);
  handleApproveRunRef.current = handleApproveRun;
  const handleRejectRunRef = useRef(handleRejectRun);
  handleRejectRunRef.current = handleRejectRun;
  const handleConfirmRequestRef = useRef(handleConfirmRequest);
  handleConfirmRequestRef.current = handleConfirmRequest;
  const handleCompactThreadRef = useRef(handleCompactThread);
  handleCompactThreadRef.current = handleCompactThread;
  const handleStopActiveRunRef = useRef(handleStopActiveRun);
  handleStopActiveRunRef.current = handleStopActiveRun;
  const handleRecallSteerRef = useRef(handleRecallSteer);
  handleRecallSteerRef.current = handleRecallSteer;
  const handleRemoveSteerRef = useRef(handleRemoveSteer);
  handleRemoveSteerRef.current = handleRemoveSteer;

  const stableApproveRun = useCallback((rid: string, opts?: SelectiveApproveOptions) => {
    void handleApproveRunRef.current(rid, opts);
  }, []);
  const stableRejectRun = useCallback((rid: string) => {
    void handleRejectRunRef.current(rid);
  }, []);
  const stableConfirmRequest = useCallback((runId: string, requestId: string, approve: boolean) => {
    void handleConfirmRequestRef.current(runId, requestId, approve);
  }, []);
  const stableCompactThread = useCallback(() => {
    void handleCompactThreadRef.current();
  }, []);
  const stableStopActiveRun = useCallback(() => {
    void handleStopActiveRunRef.current();
  }, []);
  const stableRecallSteer = useCallback((steer: QueuedSteerItem) => {
    handleRecallSteerRef.current(steer);
  }, []);
  const stableRemoveSteer = useCallback((steer: QueuedSteerItem) => {
    handleRemoveSteerRef.current(steer);
  }, []);
  const stableSendFromComposer = useCallback(
    (rawText: string) => sendPromptRef.current(rawText, undefined, false, true),
    [],
  );
  const stableInspectLibrary = useCallback(
    (tab: 'assets' | 'templates' | 'characters') => {
      if (tab === 'characters') {
        openCharacterModal(true);
      } else {
        openLibraryDrawer(true, tab);
      }
    },
    [openCharacterModal, openLibraryDrawer],
  );
  const stableSelectTask = useCallback(
    (task: { targetNodeId?: string; threadId?: string }) => {
      if (task.targetNodeId) handleFocusCanvasNode(task.targetNodeId);
      if (task.threadId) setActiveThreadId(task.threadId);
    },
    [handleFocusCanvasNode, setActiveThreadId],
  );
  const stableSwitchEngineRetry = useCallback(
    (task: TaskBoardItem) => {
      if (task.targetNodeId) {
        handleFocusCanvasNode(task.targetNodeId);
        useRuntimeStore.getState().addComposerRefNodes([task.targetNodeId]);
      }
      const curModel = (task.modelSpec || '').toLowerCase();
      const rtStatus = useRuntimeStore.getState().providerStatus;
      const altCandidates: string[] = [];
      if (!curModel.startsWith('volcengine:') && (!rtStatus.loaded || rtStatus.arkEnabled)) {
        altCandidates.push('Seedance 2.6 / 2.5');
      }
      if (!curModel.startsWith('kling:') && rtStatus.klingEnabled) {
        altCandidates.push('可灵 Kling 3.0');
      }
      if (!curModel.startsWith('minimax:') && rtStatus.minimaxEnabled) {
        altCandidates.push('海螺 MiniMax H3');
      }
      if (!curModel.startsWith('dashscope:')) {
        if (Boolean(rtStatus.dashscopeWorkspaceEnabled ?? rtStatus.dashscopeEnabled)) {
          altCandidates.push('万相 Wan 3.0 / HappyWan');
        } else if (Boolean(rtStatus.dashscopeKeyEnabled ?? rtStatus.dashscopeAudioEnabled)) {
          altCandidates.push('万相 Wan 3.0');
        }
      }
      const suggestedAlt =
        altCandidates.length > 0
          ? altCandidates.slice(0, 2).join(' 或 ')
          : curModel.includes('wan') || curModel.includes('dashscope')
            ? 'Seedance 2.6 / 2.5'
            : 'Seedance 2.5 / 可灵 Kling / 海螺 MiniMax';
      const draft = `「${task.title}」排队/渲染超时，请放弃当前卡住的任务并切换备用视频模型（${suggestedAlt}）重新生成`;
      composerBridgeRef.current?.setInputDraft(draft);
      composerBridgeRef.current?.focusTextarea();
      showToast('已定位到节点并填入切引擎重试指令，可直接发送或先点「放弃」并在画布切换模型', 'info');
    },
    [handleFocusCanvasNode, showToast],
  );

  const showLiveStreamCard = isLiveRunBusy;

  const renderMessageCardItem = (m: ReceptionMessage, idx: number) => {
    let nextUserMessage: ReceptionMessage | null = null;
    for (let j = idx + 1; j < messages.length; j += 1) {
      const cand = messages[j];
      if (cand.role === 'system_compacted' || cand.role === 'system_stopped') {
        continue;
      }
      if (cand.role === 'user') {
        nextUserMessage = cand;
      }
      break;
    }
    const isLast = idx === messages.length - 1;
    const hasBusyAction =
      m.role === 'assistant' &&
      (Boolean(m.changesetSummary && m.changesetSummary.total > 0 && m.runId && !m.reverted) ||
        Boolean(
          m.clientActions?.some(
            (a) => a.action === 'ask_specs' || a.action === 'compare_candidates',
          ),
        ) ||
        (!m.isError &&
          (m.errorCode === 'step_limit_reached' || m.errorCode === 'loop_breaker')));

    return (
      <ChatMessageCard
        key={m.id}
        message={m}
        prevMessage={idx > 0 ? messages[idx - 1] : null}
        nextMessage={nextUserMessage}
        isLastMessage={isLast}
        showLiveStreamCard={isLast ? showLiveStreamCard : false}
        readOnly={!canEditActiveCanvas}
        nodesById={nodesById}
        nodesByTitle={nodesByTitle}
        copiedId={copiedId === m.id ? copiedId : null}
        summaryOpen={Boolean(openThinkingIds[m.id])}
        reactions={reactionsByMsg[m.id] ?? EMPTY_REACTIONS}
        reactionPickerOpen={reactionPickerMsgId === m.id}
        moreMenuOpen={moreMenuMsgId === m.id}
        isRunBusy={hasBusyAction ? isRunBusy : false}
        isThisRunActive={Boolean(m.runId && threadRunId === m.runId)}
        isReverting={Boolean(m.runId && revertingRunId === m.runId)}
        downloadingActionKey={m.clientActions?.length ? downloadingActionKey : null}
        onToggleSummary={handleToggleSummary}
        onFocusNode={handleFocusCanvasNode}
        onPreviewNode={handlePreviewCanvasNode}
        onCopyText={handleCopyText}
        onToggleReaction={handleToggleReaction}
        onToggleReactionPicker={handleToggleReactionPicker}
        onToggleMoreMenu={handleToggleMoreMenu}
        onCloseMoreMenu={handleCloseMoreMenu}
        onSaveAsTextNode={handleSaveAsTextNode}
        onSendPrompt={handleCardSendPrompt}
        onRevertRun={handleCardRevertRun}
        onOpenSettings={handleOpenSettings}
        onClientAction={handleCardClientAction}
        onRecallSteer={stableRecallSteer}
      />
    );
  };

  return (
    <aside
      className={`relative flex h-full w-full flex-col bg-shell text-fg transition-opacity duration-150 @container/copilot ${
        !receptionOpen ? 'opacity-0' : willCollapse ? 'opacity-45' : 'opacity-100'
      }`}
    >
      {/* Signature Brand Sweep when a run/stream is active on the current thread */}
      {isLiveRunBusy && (
        <div className="lumen-run-sweep pointer-events-none absolute inset-x-0 top-0 z-20 h-[2px]" />
      )}

      {/* Top Header: Session Switcher + Running Dot | ContextMeter + Memory + New Session + Collapse */}
      <header className="flex h-[48px] shrink-0 items-center justify-between gap-1.5 border-b border-line px-3">
        <div className="flex min-w-0 flex-1 items-center gap-2">
          {/* Session Switcher Dropdown + Inline Rename */}
          <div ref={threadMenuRef} className="relative flex min-w-0">
            {headerRenaming ? (
              <input
                ref={headerRenameInputRef}
                type="text"
                value={headerRenameText}
                maxLength={64}
                onChange={(e) => setHeaderRenameText(e.target.value)}
                onBlur={() => {
                  if (headerRenameDoneRef.current) return;
                  void commitHeaderThreadRename();
                }}
                onKeyDown={(e) => {
                  e.stopPropagation();
                  if (e.nativeEvent.isComposing || e.keyCode === 229) return;
                  if (e.key === 'Enter') {
                    e.preventDefault();
                    void commitHeaderThreadRename();
                  } else if (e.key === 'Escape') {
                    e.preventDefault();
                    headerRenameDoneRef.current = true;
                    setHeaderRenaming(false);
                    setHeaderRenameText('');
                  }
                }}
                className="h-7 w-36 max-w-full rounded-[8px] border border-accent bg-panel px-2 text-[13px] font-semibold text-fg outline-none ring-2 ring-accent-ring"
              />
            ) : (
              <button
                type="button"
                title={
                  canRenameCurrentThread
                    ? '单击切换会话 · 双击重命名当前会话'
                    : '切换会话'
                }
                onClick={() => {
                  if (!canRenameCurrentThread) {
                    setThreadMenuOpen((v) => !v);
                    return;
                  }
                  if (headerClickTimerRef.current) {
                    window.clearTimeout(headerClickTimerRef.current);
                  }
                  headerClickTimerRef.current = window.setTimeout(() => {
                    headerClickTimerRef.current = null;
                    setThreadMenuOpen((v) => !v);
                  }, 170);
                }}
                onDoubleClick={(e) => {
                  if (!canRenameCurrentThread || !currentThread) return;
                  e.stopPropagation();
                  if (headerClickTimerRef.current) {
                    window.clearTimeout(headerClickTimerRef.current);
                    headerClickTimerRef.current = null;
                  }
                  headerRenameDoneRef.current = false;
                  setThreadMenuOpen(false);
                  setHeaderRenameText(currentThread.title);
                  setHeaderRenaming(true);
                }}
                className="inline-flex h-7 min-w-0 max-w-full items-center gap-1 rounded-[8px] px-2 text-[13px] font-semibold text-fg transition-colors hover:bg-control cursor-pointer"
              >
                <span className="truncate">{currentThreadDisplayTitle}</span>
                <ChevronDown
                  className={`h-3.5 w-3.5 shrink-0 text-fg-faint transition-transform duration-150 ${
                    threadMenuOpen ? 'rotate-180' : ''
                  }`}
                  strokeWidth={1.75}
                />
              </button>
            )}

            {threadMenuOpen && (
              <div
                style={{ zIndex: LAYERS.INLINE_POPOVER }}
                className="lumen-anim-popover-tl absolute top-full left-0 mt-1.5 w-[min(276px,calc(100vw-24px))] rounded-[12px] border border-line-strong bg-elevated p-1.5 shadow-lm-lg"
              >
                <div className="max-h-60 space-y-0.5 overflow-y-auto">
                  {threads.length === 0 ? (
                    <div className="px-2.5 py-4 text-center text-[12px] text-fg-faint">
                      {t.canvas.noThreads}
                    </div>
                  ) : (
                    threads.map((th) => {
                      const active = th.id === currentThread?.id;
                      const isRenamingRow = menuRenamingThreadId === th.id;
                      const thRun = activeRunsByThread[th.id];
                      const isThreadSpinning =
                        streamingThreadIdsSet.has(th.id) ||
                        thRun?.status === 'running' ||
                        thRun?.status === 'planning' ||
                        thRun?.status === 'waiting_generation';
                      const hasPendingConfirmForThread = pendingConfirmations.some(
                        (c) =>
                          (c.status === 'pending' || c.status === 'executing') &&
                          (c.threadId
                            ? c.threadId === th.id
                            : th.id === receptionThread?.id),
                      );
                      const isThreadWaitingApproval =
                        thRun?.status === 'waiting_approval' || hasPendingConfirmForThread;
                      const rowTitle =
                        th.role === 'reception_desk' && isDefaultReceptionTitle(th.title)
                          ? t.canvas.reception
                          : th.title;
                      const canManageRow = canEditActiveCanvas && th.role !== 'reception_desk';

                      if (isRenamingRow) {
                        return (
                          <div
                            key={th.id}
                            onClick={(e) => e.stopPropagation()}
                            className="flex items-center gap-1 rounded-[8px] border border-accent bg-panel px-2 py-1 ring-2 ring-accent-ring"
                          >
                            <input
                              ref={menuRenameInputRef}
                              type="text"
                              value={menuRenameText}
                              maxLength={64}
                              onChange={(e) => setMenuRenameText(e.target.value)}
                              onKeyDown={(e) => {
                                e.stopPropagation();
                                if (e.key === 'Enter' && !e.nativeEvent.isComposing) {
                                  e.preventDefault();
                                  void commitMenuThreadRename(th.id);
                                } else if (e.key === 'Escape') {
                                  e.preventDefault();
                                  setMenuRenamingThreadId(null);
                                  setMenuRenameText('');
                                }
                              }}
                              className="h-6 min-w-0 flex-1 bg-transparent text-[12px] font-medium text-fg outline-none"
                            />
                            <button
                              type="button"
                              title="保存"
                              disabled={!menuRenameText.trim()}
                              onClick={() => void commitMenuThreadRename(th.id)}
                              className="flex h-6 w-6 shrink-0 items-center justify-center rounded-[6px] bg-accent text-accent-fg hover:bg-accent-hover disabled:opacity-40 cursor-pointer"
                            >
                              <Check className="h-3 w-3" strokeWidth={2} />
                            </button>
                            <button
                              type="button"
                              title="取消"
                              onClick={() => {
                                setMenuRenamingThreadId(null);
                                setMenuRenameText('');
                              }}
                              className="flex h-6 w-6 shrink-0 items-center justify-center rounded-[6px] text-fg-muted hover:bg-control hover:text-fg cursor-pointer"
                            >
                              <X className="h-3 w-3" strokeWidth={1.75} />
                            </button>
                          </div>
                        );
                      }

                      return (
                        <div
                          key={th.id}
                          className={`group/thitem flex items-center justify-between gap-1 rounded-[8px] px-2 py-1.5 text-[13px] transition-colors ${
                            active
                              ? 'bg-control font-semibold text-fg'
                              : 'text-fg-muted hover:bg-hover hover:text-fg'
                          }`}
                        >
                          <button
                            type="button"
                            onClick={() => {
                              setActiveThreadId(th.id);
                              setThreadMenuOpen(false);
                            }}
                            onDoubleClick={(e) => {
                              if (!canManageRow) return;
                              e.stopPropagation();
                              setMenuRenameText(th.title);
                              setMenuRenamingThreadId(th.id);
                            }}
                            className="flex min-w-0 flex-1 items-center gap-2 text-left cursor-pointer"
                          >
                            {th.role === 'reception_desk' ? (
                              <Sparkles
                                className="h-3.5 w-3.5 shrink-0 text-accent"
                                strokeWidth={1.75}
                              />
                            ) : (
                              <MessageSquare
                                className="h-3.5 w-3.5 shrink-0 text-fg-faint"
                                strokeWidth={1.75}
                              />
                            )}
                            <span className="truncate">{rowTitle}</span>
                          </button>

                          <div className="flex shrink-0 items-center gap-1">
                            {isThreadSpinning && (
                              <Loader2
                                className="h-3.5 w-3.5 shrink-0 animate-spin text-accent"
                                aria-label="运行中"
                              />
                            )}
                            {isThreadWaitingApproval && (
                              <span
                                title="有待确认操作"
                                className="inline-flex h-4 items-center rounded-[5px] border border-warn/30 bg-warn/14 px-1.5 text-[11px] leading-none font-medium text-warn tabular-nums"
                              >
                                待确认
                              </span>
                            )}
                            {canManageRow && (
                              <div className="flex items-center gap-0.5 opacity-0 transition-opacity group-hover/thitem:opacity-100 group-focus-within/thitem:opacity-100">
                                <button
                                  type="button"
                                  title="重命名会话"
                                  onClick={(e) => {
                                    e.stopPropagation();
                                    setMenuRenameText(th.title);
                                    setMenuRenamingThreadId(th.id);
                                  }}
                                  className="flex h-6 w-6 items-center justify-center rounded-[6px] text-fg-muted hover:bg-control hover:text-fg cursor-pointer"
                                >
                                  <Pencil className="h-3 w-3" strokeWidth={1.75} />
                                </button>
                                <button
                                  type="button"
                                  title="删除会话"
                                  onClick={(e) => {
                                    e.stopPropagation();
                                    setThreadMenuOpen(false);
                                    setDeleteThreadTarget({ id: th.id, title: th.title });
                                  }}
                                  className="flex h-6 w-6 items-center justify-center rounded-[6px] text-fg-muted hover:bg-danger/12 hover:text-danger cursor-pointer"
                                >
                                  <Trash2 className="h-3 w-3" strokeWidth={1.75} />
                                </button>
                              </div>
                            )}
                          </div>
                        </div>
                      );
                    })
                  )}
                </div>

                {canEditActiveCanvas && (
                  <div className="mt-1 border-t border-line pt-1">
                    <button
                      type="button"
                      onClick={() => {
                        setThreadMenuOpen(false);
                        void createNewThreadInActiveCanvas();
                      }}
                      className="flex w-full items-center gap-2 rounded-[8px] px-2 py-1.5 text-left text-[12px] font-medium text-fg-muted transition-colors hover:bg-hover hover:text-fg cursor-pointer"
                    >
                      <Plus className="h-3.5 w-3.5 text-accent" strokeWidth={1.75} />
                      <span>{t.canvas.newChat}</span>
                    </button>
                  </div>
                )}
              </div>
            )}
          </div>

          {/* Live Running Status Indicator */}
          {isLiveRunBusy && (
            <span
              title="正在运行"
              className="inline-flex shrink-0 items-center gap-1.5 text-[12px] text-fg-faint select-none"
            >
              <span className="h-1.5 w-1.5 rounded-full bg-accent animate-pulse" />
              <span className="hidden @[380px]/copilot:inline">运行中</span>
            </span>
          )}
        </div>

        {/* Right Header Controls (Uncrowded at 310px) */}
        <div className="flex shrink-0 items-center gap-0.5">
          {canEditActiveCanvas && currentThread && (
            <ContextMeter
              usage={currentContextUsage}
              isRunBusy={isRunBusy}
              compacting={compactingThread}
              compact={isCompactHeaderMeter}
              onCompact={stableCompactThread}
            />
          )}

          <CanvasMemoryPopover readOnly={!canEditActiveCanvas} />

          {canEditActiveCanvas && (
            <Tooltip label={t.canvas.newChat} side="bottom">
              <IconButton
                size="sm"
                aria-label={t.canvas.newChat}
                onClick={() => void createNewThreadInActiveCanvas()}
              >
                <Plus className="h-4 w-4" strokeWidth={1.75} />
              </IconButton>
            </Tooltip>
          )}

          <Tooltip label="收起面板" shortcut="Ctrl+J" side="bottom">
            <IconButton
              size="sm"
              aria-label="收起面板"
              onClick={handleClosePanel}
            >
              <PanelRightClose className="h-4 w-4" strokeWidth={1.75} />
            </IconButton>
          </Tooltip>
        </div>
      </header>

      {/* Conversation Feed + Left Timeline Minimap + Floating Scroll-to-Bottom */}
      <div className="relative flex min-h-0 flex-1 overflow-hidden">
        <ChatTimelineMinimap
          messages={messages}
          activeTurnMsgId={activeTurnMsgId}
          visible={receptionOpen}
          onJumpToMessage={handleJumpToMessage}
        />

        <div
          ref={scrollContainerRef}
          tabIndex={-1}
          onScroll={handleFeedScroll}
          onWheel={handleFeedWheel}
          onTouchStart={handleFeedTouchStart}
          onTouchMove={handleFeedTouchMove}
          onPointerDown={handleFeedPointerDown}
          onKeyDown={handleFeedKeyDown}
          className={`min-w-0 flex-1 overflow-x-hidden overflow-y-auto [overflow-anchor:none] py-4 outline-none ${
            hasUserTurns ? 'pr-3.5 pl-2' : 'px-4'
          }`}
        >
          {messages.length === 0 &&
          !showTaskBoardInCurrent &&
          !showLiveStreamCard &&
          visibleConfirmations.length === 0 ? (
            <div className="flex h-full flex-col items-center justify-center px-4 text-center">
              <div className="mb-3.5 flex h-10 w-10 items-center justify-center rounded-[12px] border border-line bg-panel shadow-lm-sm">
                <LumenLogo size={22} tone={isDark ? 'light' : 'dark'} />
              </div>
              <h2 className="text-[14px] font-semibold text-fg">{currentThreadDisplayTitle}</h2>
            </div>
          ) : (
            <div className="space-y-5">
              {hasMoreOlderMessages && messages.length > 0 && (
                <div className="flex justify-center pb-1">
                  <button
                    type="button"
                    disabled={loadingOlderMessages}
                    onClick={() => void handleLoadOlderMessages()}
                    className="inline-flex h-7 items-center gap-1.5 rounded-full border border-line bg-control/85 px-3 text-[12px] font-medium text-fg-muted transition-colors hover:border-line-strong hover:bg-hover hover:text-fg disabled:cursor-not-allowed disabled:opacity-60 cursor-pointer"
                  >
                    {loadingOlderMessages ? (
                      <>
                        <Loader2 className="h-3.5 w-3.5 animate-spin text-accent" />
                        <span>正在加载更早的对话...</span>
                      </>
                    ) : (
                      <span>加载更早的对话</span>
                    )}
                  </button>
                </div>
              )}

              {isVirtualized ? (
                <div
                  style={{
                    height: `${rowVirtualizer.getTotalSize()}px`,
                    width: '100%',
                    position: 'relative',
                  }}
                >
                  {rowVirtualizer.getVirtualItems().map((virtualRow) => {
                    const idx = virtualRow.index;
                    const m = messages[idx];
                    if (!m) return null;
                    const hasElevatedPopover =
                      reactionPickerMsgId === m.id || moreMenuMsgId === m.id;
                    return (
                      <div
                        key={virtualRow.key}
                        data-index={idx}
                        ref={rowVirtualizer.measureElement}
                        data-chat-user-msg-id={m.role === 'user' ? m.id : undefined}
                        style={{
                          position: 'absolute',
                          top: 0,
                          left: 0,
                          width: '100%',
                          transform: `translateY(${virtualRow.start}px)`,
                          zIndex: hasElevatedPopover ? LAYERS.INLINE_POPOVER : undefined,
                        }}
                        className={
                          m.role === 'user' && highlightedMsgId === m.id
                            ? 'lumen-chat-jump-highlight'
                            : undefined
                        }
                      >
                        {renderMessageCardItem(m, idx)}
                      </div>
                    );
                  })}
                </div>
              ) : (
                messages.map((m, idx) => {
                  const card = renderMessageCardItem(m, idx);
                  if (m.role !== 'user') return card;
                  return (
                    <div
                      key={m.id}
                      data-chat-user-msg-id={m.id}
                      className={
                        highlightedMsgId === m.id ? 'lumen-chat-jump-highlight' : undefined
                      }
                    >
                      {card}
                    </div>
                  );
                })
              )}

              <LiveStreamSection
                receptionOpen={receptionOpen}
                currentThreadId={currentThreadId}
                isRunBusy={isRunBusy}
                threadRunStatus={threadRunStatus}
                threadRunId={threadRunId}
                showTaskBoardInCurrent={showTaskBoardInCurrent}
                approvingRunId={approvingRunId}
                rejectingRunId={rejectingRunId}
                onApproveRun={stableApproveRun}
                onRejectRun={stableRejectRun}
                nodesById={nodesById}
                nodesByTitle={nodesByTitle}
                onFocusNode={handleFocusCanvasNode}
                onPreviewNode={handlePreviewCanvasNode}
                onSendPrompt={handleCardSendPrompt}
                onOpenSettings={handleOpenSettings}
                visibleQueuedSteers={visibleQueuedSteers}
                busySteerId={busySteerId}
                onRecallSteer={stableRecallSteer}
                onRemoveSteer={stableRemoveSteer}
                downloadingActionKey={downloadingActionKey}
                onClientAction={handleCardClientAction}
                readOnly={!canEditActiveCanvas}
                onStreamContentChange={handleAutoFollowContentGrowth}
              />

              <DrawerDeleteConfirmationCards
                confirmations={visibleConfirmations}
                confirmingRequestId={confirmingRequestId}
                confirmingRequestIds={confirmingRequestIds}
                readOnly={!canEditActiveCanvas}
                folderCanEdit={activeFolderCanEdit}
                onInspectLibrary={stableInspectLibrary}
                onFocusNode={handleFocusCanvasNode}
                onConfirmRequest={stableConfirmRequest}
              />

              {showTaskBoardInCurrent && (
                <TaskBoardPanel
                  title={t.canvas.taskBoardTitle}
                  tasks={activeRunTaskBoard}
                  backgroundLandingTasks={backgroundLandingTaskBoard}
                  canvasId={activeCanvasId}
                  isRunBusy={isRunBusy}
                  threadRunStatus={threadRunStatus}
                  threadRunId={threadRunId}
                  approvingRunId={approvingRunId}
                  rejectingRunId={rejectingRunId}
                  readOnly={!canEditActiveCanvas}
                  onStopRun={stableStopActiveRun}
                  onSelectTask={stableSelectTask}
                  onSwitchEngineRetry={stableSwitchEngineRetry}
                  onApproveRun={stableApproveRun}
                  onRejectRun={stableRejectRun}
                />
              )}
            </div>
          )}
        </div>

        {/* One-Click Scroll-to-Bottom Floating Button */}
        {showScrollToBottom && (messages.length > 0 || showLiveStreamCard) && (
          <div
            style={{ zIndex: LAYERS.DOCK_DRAWER + 2 }}
            className={`pointer-events-none absolute right-0 bottom-3 flex justify-center ${
              hasUserTurns ? 'left-[22px]' : 'left-0'
            }`}
          >
            <div className="group/stb pointer-events-auto relative flex flex-col items-center">
              <span className="pointer-events-none absolute bottom-full mb-1.5 whitespace-nowrap rounded-full border border-line-strong bg-elevated/95 px-2.5 py-1 text-[11.5px] font-medium text-fg-muted opacity-0 shadow-lm-md backdrop-blur-md translate-y-1 transition-all duration-150 ease-[var(--ease-out-smooth)] group-hover/stb:translate-y-0 group-hover/stb:opacity-100">
                {isLiveRunBusy ? '有新输出 · 回到当前聊天' : '回到当前聊天'}
              </span>
              <button
                type="button"
                aria-label="回到当前聊天"
                onClick={() => scrollFeedToBottom('smooth')}
                className="lumen-anim-pill-float relative flex h-8 w-8 items-center justify-center rounded-full border border-line-strong bg-elevated/95 text-fg shadow-lm-md backdrop-blur-md transition-all duration-150 hover:scale-105 hover:bg-control active:scale-95 cursor-pointer"
              >
                <ArrowDown className="h-4 w-4" strokeWidth={1.85} />
                {isLiveRunBusy && (
                  <span
                    aria-hidden="true"
                    className="absolute -top-0.5 -right-0.5 flex h-2.5 w-2.5"
                  >
                    <span className="absolute inline-flex h-full w-full animate-ping rounded-full bg-accent opacity-70" />
                    <span className="relative inline-flex h-2.5 w-2.5 rounded-full bg-accent" />
                  </span>
                )}
              </button>
            </div>
          </div>
        )}
      </div>

      {/* Bottom Composer Card (isolated leaf component owning composerDraft & attachments) */}
      <div ref={composerContainerRef} className="shrink-0">
        <DrawerComposer
          activeCanvasId={activeCanvasId}
          activeFolderId={activeFolderId}
          activeFolderName={activeFolderName}
          activeFolderCanEdit={activeFolderCanEdit}
          canEditActiveCanvas={canEditActiveCanvas}
          activeCanvasOwnerName={activeCanvasOwnerName}
          activeCanvasPendingRequestId={activeCanvasPendingRequestId}
          activeCanvasTitle={activeCanvasTitle}
          receptionOpen={receptionOpen}
          currentThreadId={currentThreadId}
          currentThreadTitle={currentThread?.title || '当前会话'}
          isRunBusy={isRunBusy}
          isSubmittingSend={inFlightSendCount > 0}
          nodesById={nodesById}
          allMentionableNodes={allMentionableNodes}
          onFocusNode={handleFocusCanvasNode}
          onSendFromComposer={stableSendFromComposer}
          onStopActiveRun={stableStopActiveRun}
          composerBridgeRef={composerBridgeRef}
        />
      </div>

      {/* Confirmed Thread Delete Dialog */}
      <ConfirmDialogModal
        open={Boolean(deleteThreadTarget)}
        title="删除会话"
        description={`确定删除会话「${deleteThreadTarget?.title || ''}」吗？会话内的历史消息将被永久移除，画布上的节点不会受影响。`}
        confirmLabel="确认删除"
        cancelLabel="取消"
        danger
        loading={deletingThread}
        onCancel={() => {
          if (!deletingThread) setDeleteThreadTarget(null);
        }}
        onConfirm={() => void handleConfirmDeleteThread()}
      />
    </aside>
  );
}
