import { scrollBehavior } from '@/lib/motion';
import { submitApproval } from '@/store/approvalReceipt';
import { captureTurn } from './turnBinding';
import { agentSetupHint } from '@/lib/agentSetup';
import { shortcut } from '@/lib/canvasShortcuts';
import { withTimelineTarget } from '@/lib/timelineTarget';
import { captureApprovalGuard } from '@/components/chat/useApprovalSelection';
import { recordStopReceipt } from '@/store/stopReceipt';
import { groupRetryHistory } from '@/lib/agentFeedback';
import { getSessionGeneration } from '@/store/useNavigationStore';
import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState
} from 'react';
import { useVirtualizer } from '@tanstack/react-virtual';
import {
  ArrowDown, Check,
  ChevronDown, Loader2, MessageSquare, PanelRightClose,
  Pencil,
  Plus, Sparkles, Trash2, X
} from 'lucide-react';
import {
  buildUploadedNodeOutput,
  compactThreadMemoryApi,
  confirmAgentActionApi,
  deleteQueuedSteerApi,
  downloadBatchZipApi,
  fetchCanvasRuntimeSnapshot,
  fetchThreadMessagesApi,
  revertReceptionRunApi,
  stopReceptionRunApi,
  triggerCanvasReceptionRun as triggerReceptionRun
} from '@/api';
import {
  DrawerDeleteConfirmationCards,
  formatConfirmResolvedToast,
  isStaleConfirmationError,
  type SelectiveApproveOptions,
} from '@/components/chat/ApprovalCards';
import {
  ChatMessageCard,
  type SendPromptOptions,
} from '@/components/chat/ChatMessageCard';
import { ChatTimelineMinimap } from '@/components/chat/ChatTimelineMinimap';
import { formatTokens, revertLabel } from '@/components/chat/chatHelpers';
import {
  type AttachedComposerFile, type UploadedAssetPayload
} from '@/components/chat/ComposerAttachmentStrip';
import {
  CanvasMemoryPopover
} from '@/components/chat/CanvasMemoryPopover';
import { ContextMeter } from '@/components/chat/ContextMeter';
import {
  TaskBoardPanel
} from '@/components/chat/TaskProgressPanel';
import { ConfirmDialogModal } from '@/components/common/ConfirmDialogModal';
import { LumenLogo } from '@/components/common/LumenLogo';
import { IconButton, Tooltip } from '@/components/ui';
import {
  isAgentProviderConfigured,
} from '@/config/agentPreferences';
import { useEscapeLayer } from '@/hooks/useEscapeLayer';
import { useI18n } from '@/lib/i18n';
import { LAYERS } from '@/lib/layers';
import {
  resolveEffectiveGenerationMode
} from '@/lib/generationModeSync';
import { downloadReceipts } from '@/lib/delivery';
import { markGeneration } from '@/lib/generationTiming';
import { composerFactsKey } from '@/lib/mediaFacts';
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
  type AgentClientAction, DEFAULT_CONTEXT_WINDOW,
  DEFAULT_LIMIT_TOKENS,
  DEFAULT_PRECOMPACT_TOKENS, type LumenNode,
  type MessageAttachmentItem,
  type NodeModality,
  type ReceptionMessage,
  type SelectedStyleRef, type TaskBoardItem
} from '@/types/canvas';

import { EMPTY_REACTIONS, EMPTY_MESSAGES, EMPTY_STR_ARR, EMPTY_STR_SET, VIRTUALIZE_THRESHOLD, shouldPreferNodeForTitle, isDefaultReceptionTitle } from './drawerHelpers';
import { DrawerComposer, type DrawerComposerBridge } from './DrawerComposer';
import { LiveStreamSection } from './LiveStreamSection';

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

  // Split nodePillSig (id/modality/title/thumb/url/color/lastVerTs/active version — NO prompt/output.text)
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
          sig += `M:${n.id}:${n.data.modality}:${title}:${thumb}:${url}:${lastVerTs}:${composerFactsKey(n)}|`;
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

  const rawMessages = useRuntimeStore((s) =>
    currentThreadId ? (s.messagesByThread[currentThreadId] ?? EMPTY_MESSAGES) : EMPTY_MESSAGES,
  );
  const messages = useMemo(() => groupRetryHistory(rawMessages), [rawMessages]);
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

      if (behavior === 'smooth' && scrollBehavior() === 'smooth') {
        smoothScrollingToBottomRef.current = true;
        el.scrollTo({ top: el.scrollHeight, behavior: scrollBehavior() });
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
          behavior: scrollBehavior(),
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
          el.scrollTo({ top: clampedTarget, behavior: scrollBehavior() });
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
      if (window.innerWidth < 720) useCanvasStore.getState().setReceptionOpen(false);
      pulseHighlightNode(nodeId);
      runWithoutTemporalHistory(() => {
        useCanvasStore.setState((s) => ({
          nodes: s.nodes.map((n) => ({ ...n, selected: n.id === nodeId })),
          graphMetaVersion: s.graphMetaVersion + 1,
        }));
      });
      requestViewportFocus({ nodeIds: [nodeId], highlight: true, ts: Date.now(), agent: 'requested' });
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
      if (res.finished || (res.finished == null && res.reverted > 0)) markRunMessagesReverted(runId, res.revert_summary);
      if (res.reverted === 0 && res.finished && !skippedList.length) {
        showToast(revertLabel(res.revert_summary), res.revert_summary?.skipped ? 'warning' : 'info');
        return;
      }
      if (res.reverted === 0) {
        showToast(
          skippedSummary
            ? `未能撤销任何变更（跳过 ${skippedList.length} 项：${skippedSummary}）`
            : '没有可撤销的操作',
          'warning',
        );
        return;
      }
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
    if (!opts?.approvedTaskIds?.length || !opts.reviewedTasks) return;
    const targetTid = resolveThreadIdForRun(
      runId,
      currentThread?.id ?? activeThreadId ?? receptionThread?.id,
    );
    const isCurrent = captureApprovalGuard(originCanvasId, runId, targetTid, [...opts.approvedTaskIds, ...(opts.skippedTaskIds ?? [])]);
    setApprovingRunId(runId);
    try {
      const res = await submitApproval(originCanvasId, runId, { approve: opts }, isCurrent);
      if (!res || !isCurrent()) return;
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
      if (!isCurrent()) return;
      showToast(err instanceof Error ? err.message : '确认继续生成失败', 'warning');
    } finally {
      setApprovingRunId((cur) => (cur === runId ? null : cur));
    }
  };

  const handleRejectRun = async (runId: string, taskIds: string[]) => {
    if (!taskIds.length) return;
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
    const isCurrent = captureApprovalGuard(originCanvasId, runId, targetTid, taskIds);
    setRejectingRunId(runId);
    try {
      const res = await submitApproval(originCanvasId, runId, { skip: taskIds }, isCurrent);
      if (!res || !isCurrent()) return;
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
      if (!isCurrent()) return;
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
    const submissionSession = getSessionGeneration();
    const originCanvasId = useCanvasStore.getState().activeCanvasId || activeCanvasId;
    const originComposerThreadId = currentThread?.id ?? receptionThread?.id ?? '';
    if (!text || !originCanvasId) return false;

    const baseNodeIds =
      explicitNodeIds ??
      bridge?.getEffectiveRefIds() ??
      Array.from(new Set(useRuntimeStore.getState().composerRefNodeIds));
    if (fromComposer && !explicitNodeIds) {
      text = withTimelineTarget(text, useRuntimeStore.getState().timelineTarget, baseNodeIds);
    }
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
    const { characterIds: resolvedCharacterIds, turnBinding } = captureTurn(
      text, cvsForChars.nodes, baseNodeIds, rawAmbientSelectedIds, latestCharacterCards,
      fromComposer && bridge ? bridge.getComposerCharacterIds() : [],
      fromComposer ? useRuntimeStore.getState().literalCharacterIds : [], retryOpts,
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
    const setupHint = agentSetupHint(curAgentModel, curProvider);
    if (!bypassByok && setupHint) {
      useRuntimeStore
        .getState()
        .setPendingByokAction(() =>
          sendPromptRef.current(text, baseNodeIds, true, fromComposer, {
            ...retryOpts, focusedNodeIds: rawAmbientSelectedIds, characterIds: resolvedCharacterIds, turnBinding,
            ...(submittedStyleRefs.length > 0 ? { styleRefs: submittedStyleRefs } : {}),
            ...(submittedStyleCardIds.length > 0
              ? { styleCardIds: submittedStyleCardIds }
              : {}),
            ...(submittedStyleTitles.length > 0
              ? { styleTitles: submittedStyleTitles }
              : {}),
          }).then(() => undefined),
        );
      showToast(setupHint, 'info');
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
        if (submissionSession !== getSessionGeneration() || useCanvasStore.getState().activeCanvasId !== originCanvasId) {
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

    if (submissionSession !== getSessionGeneration() || useCanvasStore.getState().activeCanvasId !== originCanvasId) {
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
      resolvedAssets.forEach(({ item, asset }) => {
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
        const nid = addNode(resolvedModality, basePos, {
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

    useRuntimeStore.getState().rememberPrompt({
      canvasId: originCanvasId, threadId: targetThreadId, launchId,
      retryOf: retryOpts?.retryOf,
      text,
      selectedNodeIds: boundNodeIds,
      ...(ambientFocusedIds.length > 0 ? { focusedNodeIds: ambientFocusedIds } : {}),
      pointAnchor: submittedAnchor ?? undefined,
      characterIds: resolvedCharacterIds.length > 0 ? resolvedCharacterIds : undefined, turnBinding,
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
          if (submissionSession === getSessionGeneration() && useCanvasStore.getState().activeCanvasId === originCanvasId) {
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
        retryOf: retryOpts?.retryOf,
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
        turnBinding, characterIds: resolvedCharacterIds,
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
      if (submissionSession !== getSessionGeneration()) return false;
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
        retryOfRunId: retryOpts?.retryOfRunId,
        threadId: targetThreadId || undefined,
        selectedNodeIds: boundNodeIds,
        focusedNodeIds: ambientFocusedIds,
        attachments: wireAttachments,
        generationMode: effectiveGenMode,
        pointAnchor: submittedAnchor,
        ...(submittedAnnotations ? { annotations: submittedAnnotations } : {}),
        ...(submittedCommentIds ? { commentIds: submittedCommentIds } : {}),
        ...(viewportRect ? { viewportRect } : {}),
        turnBinding, characterIds: resolvedCharacterIds,
        ...(submittedStyleCardIds.length > 0 ? { styleCardIds: submittedStyleCardIds } : {}),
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
      if (submissionSession !== getSessionGeneration() || useCanvasStore.getState().activeCanvasId !== originCanvasId) return false;
      const msg = err instanceof Error ? err.message : '发送失败，请检查配置后重试';
      if (targetThreadId) {
        if (wasWaitingApproval) {
          rollbackOptimisticApprovalReplace(targetThreadId);
        } else if (!hadExistingRun) {
          clearThreadStreaming(targetThreadId, 'pending');
        }
      }
      useRuntimeStore.getState().setComposerBanner({ kind: 'error', retry: { launchId }, text: msg });
      if (targetThreadId) {
        appendThreadMessage(targetThreadId, {
          id: `msg_err_${Date.now()}`,
          role: 'assistant',
          isError: true,
          launchId,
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
    recordStopReceipt(targetTid, targetRid, stopRes);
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
  const stableRejectRun = useCallback((rid: string, ids: string[]) => {
    void handleRejectRunRef.current(rid, ids);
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
      showToast('已填入切换模型的指令，尚未发送', 'info');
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
      className={`relative flex h-full w-full flex-col bg-panel text-fg transition-opacity duration-150 @container/copilot ${
        !receptionOpen ? 'opacity-0' : willCollapse ? 'opacity-45' : 'opacity-100'
      }`}
    >
      {/* Signature Brand Sweep when a run/stream is active on the current thread */}
      {isLiveRunBusy && (
        <div className="lumen-run-sweep pointer-events-none absolute inset-x-0 top-0 z-20 h-[2px]" />
      )}

      {/* Top Header: Session Switcher + Running Dot | ContextMeter + Memory + New Session + Collapse */}
      <header className="lm-agent-heading flex min-h-[52px] shrink-0 items-center justify-between gap-1.5 border-b border-line px-3.5">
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
                className="inline-flex h-7 min-w-0 max-w-full items-center gap-1 rounded-[8px] px-2 text-input font-semibold text-fg transition-colors hover:bg-control cursor-pointer"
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

          <Tooltip label="收起面板" shortcut={shortcut('Ctrl+J')} side="bottom">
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
