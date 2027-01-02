import { nodeLabel } from '@/lib/nodeIdentity';
import { useAgentOptions } from '@/hooks/useAgentOptions';
import { TargetThumbnail, targetPreview } from './TargetThumbnail';
import { ComposerScope } from '@/components/chat/ComposerScope';
import {
  memo,
  type MutableRefObject,
  useCallback,
  useId,
  useEffect,
  useMemo,
  useRef,
  useState,
} from 'react';
import {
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
  Mic,
  Palette,
  Plus,
  ShieldCheck,
  SlidersHorizontal,
  Sparkles,
  Square,
  SquareDashedMousePointer,
  Timer,
  TimerOff,
  Upload,
  UserRound,
  X,
  Zap,
} from 'lucide-react';
import { updateUserPreferencesApi, uploadAssetApi } from '@/api';
import { McpPlusMenuSection } from '@/components/common/McpPlusMenuSection';
import { AgentSignalBars } from '@/components/chat/chatHelpers';
import {
  type AttachedComposerFile,
  ComposerAttachmentStrip,
  type UploadedAssetPayload,
} from '@/components/chat/ComposerAttachmentStrip';
import { getMemoryScopeBannerLabel, undoSavedMemory } from '@/components/chat/CanvasMemoryPopover';
import { usePromptHistory } from '@/components/chat/usePromptHistory';
import { useVoiceAsr } from '@/components/chat/useVoiceAsr';
import {
  type AtMentionCandidate,
  AtMentionMenu,
  type AtMentionMatch,
  buildAtMentionCandidates,
  countMentionOccurrences,
  detectAtMentionAtCursor,
  spliceAtMention,
  stripSingleMentionTokenFromText,
} from '@/components/common/AtMentionMenu';
import { GenerationModeChip } from '@/components/common/GenerationModeChip';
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
import { Button, Tooltip } from '@/components/ui';
import {
  DEFAULT_GENERATION_MODE,
  isAgentProviderConfigured,
  isVolcengineAgentModel,
} from '@/config/agentPreferences';
import {
  type MediaQualityTier,
} from '@/config/models';
import { useEscapeLayer } from '@/hooks/useEscapeLayer';
import { resolveActiveCanvasUploadSpace } from '@/lib/canvasUpload';
import { LAYERS } from '@/lib/layers';
import { resolveEffectiveGenerationMode, switchGenerationMode } from '@/lib/generationModeSync';
import { validateMediaUploadFile } from '@/lib/mediaTools';
import { useAuthStore } from '@/store/useAuthStore';
import { mergeActiveCharacterCards, useCanvasStore } from '@/store/useCanvasStore';
import { usePreferencesStore } from '@/store/usePreferencesStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import { type GenerationAutonomy, type LumenNode, type StyleCardItem } from '@/types/canvas';

import { EMPTY_STR_ARR, EMPTY_STYLE_REFS, hasCharacterAtMentionInText } from './drawerHelpers';
export interface DrawerComposerBridge {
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
export const DrawerComposer = memo(function DrawerComposer({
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
  const { copy, generationModes, agentModels, thinkingLevels, qualityTiers } = useAgentOptions();
  const activeGenModeOpt =
    generationModes.find((o) => o.id === currentGenMode) ?? generationModes[0];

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
    () => (composerRefNodeIds.length > 0 ? Array.from(new Set(composerRefNodeIds)) : EMPTY_STR_ARR),
    [composerRefNodeIds],
  );

  const ambientSelectedIds = useMemo(() => {
    if (selectedCanvasIds.length === 0) return EMPTY_STR_ARR;
    const excludedSet = new Set(excludedSelectedIds);
    const explicitSet = new Set(composerRefNodeIds);
    const list = selectedCanvasIds.filter((id) => !excludedSet.has(id) && !explicitSet.has(id));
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
  const draftHint = useId();
  const warningId = useId();
  const replaceWarning = copy('发送新指令将取消待确认的生成','傳送新指令會取消待確認的生成','Sending will cancel the pending generation');
  const addLabel = copy('添加参考、角色卡或外部连接器','加入參考、角色卡或外部連接器','Add references, characters or connectors');
  const markLabel = copy('圈画给 Agent', '圈畫給 Agent', 'Mark for Agent');
  const voiceLabel = copy('语音输入', '語音輸入', 'Voice input');
  const stopLabel = copy('停止本次回复', '停止本次回覆', 'Stop response');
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
      const trigger = compactSettingsOpen ? compactSettingsBtnRef.current :
        composerBoxRef.current?.querySelector<HTMLButtonElement>('button[aria-haspopup][aria-expanded="true"]');
      if (composerBoxRef.current?.contains(document.activeElement)) {
        trigger?.focus({ preventScroll: true });
      }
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
        useRuntimeStore.setState(s => ({ literalCharacterIds: s.literalCharacterIds.filter(id => id !== item.card.id) }));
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

  const isSlashDismissed = slashDismissedForInput !== null && slashDismissedForInput === input;

  const slashQuery = useMemo(() => {
    if (!receptionOpen || !canEditActiveCanvas || atMatch || hashMatch || isSlashDismissed) {
      return null;
    }
    return detectSlashCommandQuery(input);
  }, [atMatch, canEditActiveCanvas, hashMatch, input, isSlashDismissed, receptionOpen]);

  const slashCandidates = useMemo(() => filterSlashCommands(slashQuery), [slashQuery, copy]);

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
      if (nodeTitle && useRuntimeStore.getState().timelineTarget?.nodeId !== rid) {
        setInput((prev) => stripSingleMentionTokenFromText(prev, nodeTitle));
      }
      if (useRuntimeStore.getState().composerRefNodeIds.includes(rid)) {
        if (useRuntimeStore.getState().timelineTarget?.nodeId === rid) {
          useRuntimeStore.getState().showToast('已移除精剪目标。如需继续，请从剪辑台重新选择', 'info');
        }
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
    useCanvasStore
      .getState()
      .onNodesChange(
        ambientSelectedIds.map((id) => ({ id, type: 'select' as const, selected: false })),
      );
  }, [ambientSelectedIds, excludeSelectedNodeId]);

  const ambientNode = ambientSelectedIds.length === 1 ? nodesById.get(ambientSelectedIds[0]) : undefined;
  const firstAmbientTitle = ambientNode ? nodeLabel(nodesById, ambientNode, copy) : '';
  const uploadCount = attachedFiles.filter(f => f.status === 'uploading').length;
  const readyCount = attachedFiles.filter(f => f.status === 'done').length;
  const errorCount = attachedFiles.length - uploadCount - readyCount;
  const delivery = [
    uploadCount && copy(`上传中 ${uploadCount}`, `上傳中 ${uploadCount}`, `Uploading ${uploadCount}`),
    readyCount && copy(`${readyCount} 个已上传，待发送`, `${readyCount} 個已上傳，待傳送`, `${readyCount} uploaded, not sent`),
    errorCount && copy(`${errorCount} 个上传失败`, `${errorCount} 個上傳失敗`, `${errorCount} failed`),
  ].filter(Boolean).join(' · ');
  const policy = [
    (isCollapsedToSettingsPill || isCompactGenMode) && currentGenMode !== 'smart' && activeGenModeOpt.shortLabel,
    agentWebSearch && !showWebSearchLabel && copy('联网已开启','聯網已開啟','Web on'),
  ].filter(Boolean).join(' · ');

  const ambientSummaryLabel = useMemo(() => {
    const total = ambientSelectedIds.length;
    if (total === 0) return '';
    if (total === 1) return copy('仅选中 · ', '僅選取 · ', 'Selected · ') + firstAmbientTitle;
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
  }, [ambientSelectedIds, firstAmbientTitle, nodesById, copy]);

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
        prev.map((f) => (f.id === itemId ? { ...f, status: 'uploading', error: undefined } : f)),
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
              prev.map((f) => (f.id === itemId ? { ...f, status: 'error', error: errMsg } : f)),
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

  const lastExpandTick = useRef(composerExpandTick);
  useEffect(() => {
    const requestedFocus = composerExpandTick > lastExpandTick.current;
    lastExpandTick.current = composerExpandTick;
    if (!canEditActiveCanvas) return;
    if (receptionOpen && (composerExpandTick > 0 || currentThreadId)) {
      const focusAtRequest = document.activeElement;
      const frame = requestAnimationFrame(() => {
        const el = textareaRef.current;
        if (el) {
          const m = detectAtMentionAtCursor(el.value, el.selectionStart, mentionSourcesRef.current);
          setAtMatch(m);
          setHashMatch(m ? null : detectHashStyleAtCursor(el.value, el.selectionStart));
        }
        const activeEl = document.activeElement;
        // The drawer can finish loading after a user starts operating a splitter
        // or another control outside the stage. Only an explicit request may take focus.
        if (useRuntimeStore.getState().assetDrawerOpen) return;
        if (activeEl && activeEl !== document.body && activeEl !== el &&
            !activeEl.closest('[data-agent-panel-toggle]') &&
            (!requestedFocus || activeEl !== focusAtRequest)) return;
        if (
          activeEl instanceof HTMLInputElement ||
          (activeEl instanceof HTMLTextAreaElement && activeEl !== el) ||
          (activeEl instanceof HTMLElement && activeEl.isContentEditable)
        ) {
          return;
        }
        el?.focus();
      });
      return () => cancelAnimationFrame(frame);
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
    agentModels.find((m) => m.id === agentModel) ?? agentModels[0];
  const activeThinkingOpt =
    thinkingLevels.find((o) => o.id === agentThinkingEffort) ?? thinkingLevels[0];
  const activeMediaTierOpt =
    qualityTiers.find((o) => o.id === mediaQualityTier) ??
    qualityTiers[0];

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
          className={`lm-agent-input relative flex flex-col gap-2 rounded-[18px] border bg-panel px-3.5 pt-3 pb-2.5 shadow-lm-sm transition-[border-color,box-shadow] duration-150 focus-within:border-accent/55 focus-within:ring-3 focus-within:ring-accent-ring ${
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

          <ComposerScope text={input} nodes={allMentionableNodes} refs={effectiveComposerRefIds}
            ambient={ambientSelectedIds} cards={mergedCharacterCards}
            picked={composerCharacterIds} />
          {ambientSelectedIds.length > 0 && (
            <div className="flex min-w-0 items-center pr-7">
              <div className="lm-selection inline-flex w-full items-center gap-2 text-caption text-fg-muted">
                <button
                  type="button"
                  title={ambientSummaryLabel}
                  onClick={() => onFocusNode(ambientSelectedIds[0])}
                  className="inline-flex min-w-0 flex-1 cursor-pointer items-center gap-2 rounded-lg hover:text-fg"
                >
                  {ambientNode?.type === 'mediaNode' && (
                    <TargetThumbnail modality={ambientNode.data.modality} src={targetPreview(ambientNode.data.modality, ambientNode.data.output)} />
                  )}
                  <span className="max-w-[185px] truncate">{ambientSummaryLabel}</span>
                </button>
                <button
                  type="button"
                  title={copy("引用到本条指令", "引用至這條指令", "Include with this message")}
                  onClick={handlePromoteAmbientToRefs}
                  className="shrink-0 rounded-[4px] px-1 font-medium text-accent transition-colors hover:bg-accent-soft cursor-pointer"
                >
                  {copy('+ 引用', '+ 引用', '+ Reference')}
                </button>
                <button
                  type="button"
                  aria-label={copy("忽略当前画布选中项", "忽略目前選取項目", "Ignore selection")}
                  onClick={() => { handleDismissAmbientSelection(); textareaRef.current?.focus(); }}
                  className="inline-flex size-[24px] shrink-0 items-center justify-center rounded-full text-fg-muted transition-colors hover:bg-control hover:text-fg cursor-pointer"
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

          {delivery && <p role="status" className="pr-7 text-caption text-fg-muted">{delivery}</p>}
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
            onEmpty={() => textareaRef.current?.focus({ preventScroll: true })}
            className={hasComposerClearable ? 'pr-7' : undefined}
          />

          {isWaitingApproval && (
            <p id={warningId} className="text-caption font-medium text-warn">{replaceWarning}</p>
          )}
          {policy && (
            <p className={`text-caption font-medium ${currentGenMode === 'auto' ? 'text-warn' : 'text-accent'}`}>{policy}</p>
          )}
          <span id={draftHint} className="sr-only">
            {copy('文字在本标签页保留 12 小时，退出清除。刷新后需重新添加附件。',
              '文字在本分頁保留 12 小時，登出清除。重新整理後請重新加入附件。',
              'Text stays in this tab for 12 hours or until sign-out. Reattach files after reloading.')}
          </span>
          <textarea
            aria-label={copy('给 Agent 的指令', '給 Agent 的指令', 'Message Agent')}
            aria-describedby={isWaitingApproval ? warningId + ' ' + draftHint : draftHint}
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
                ? undefined
                : isRunBusy
                  ? copy('补充指令，下一步处理','補充指令，下一步處理','Add instructions for the next step')
                  : allMentionableNodes.length
                    ? copy('告诉 Agent 下一步怎么改','告訴 Agent 下一步怎麼改','What should the Agent do next?')
                    : copy('想创作什么？','想創作什麼？','What would you like to create?')
            }
            className={`min-h-[40px] max-h-[140px] w-full resize-none bg-transparent text-body leading-relaxed text-fg placeholder:text-fg-faint outline-none ${
              hasComposerClearable ? 'pr-7' : ''
            }`}
          />

          <div
            ref={toolbarRowRef}
            className="lm-composer-tools relative flex items-center justify-between gap-1.5 pt-0.5"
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
                    <span>{copy('本画布 · 生成方式','此畫布 · 生成方式','Canvas generation')}</span>
                    <span className={currentGenMode === 'auto' ? 'text-warn' : 'text-fg-muted'}>
                      {activeGenModeOpt.label}
                    </span>
                  </div>
                  <div className="grid grid-cols-3 gap-1 rounded-[9px] bg-control/80 p-0.5">
                    {generationModes.map((opt) => {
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
                    <span>{copy('默认选模策略','預設模型選擇','Model selection')}</span>
                    <span className="text-fg-muted">{activeMediaTierOpt.label}</span>
                  </div>
                  <div className="grid grid-cols-3 gap-1 rounded-[9px] bg-control/80 p-0.5">
                    {qualityTiers.map((opt) => {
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
                    <span>{copy('思考强度','思考強度','Reasoning')}</span>
                    <span className="text-fg-muted">{activeThinkingOpt.label}</span>
                  </div>
                  <div className="grid grid-cols-5 gap-1 rounded-[9px] bg-control/80 p-0.5">
                    {thinkingLevels.map((opt) => {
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
                      <span>{copy('选择文件并上传', '選擇檔案並上傳', 'Choose files to upload')}</span>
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
                        <UserRound className="h-4 w-4 shrink-0 text-fg-muted" strokeWidth={1.75} />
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
                        <Palette className="h-4 w-4 shrink-0 text-fg-muted" strokeWidth={1.75} />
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
                  aria-label={addLabel}
                  onClick={() => {
                    setPlusMenuOpen((v) => !v);
                    setAgentModelMenuOpen(false);
                    setAgentThinkingMenuOpen(false);
                    setMediaTierMenuOpen(false);
                    setGenModeMenuOpen(false);
                    setCompactSettingsOpen(false);
                  }}
                  title={addLabel}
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
                    {agentModels.map((opt) => {
                      const isSelected = opt.id === agentModel;
                      const optConfigured =
                        !providerStatus.loaded || isAgentProviderConfigured(opt.id, providerStatus);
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
                  aria-label={copy('选项', '選項', 'Options')}
                  aria-expanded={compactSettingsOpen}
                  onClick={() => {
                    setCompactSettingsOpen((v) => !v);
                    setPlusMenuOpen(false);
                    setAgentModelMenuOpen(false);
                  }}
                  title={[activeGenModeOpt.label, activeThinkingOpt.label, activeMediaTierOpt.label,
                    agentWebSearch ? copy('联网开','聯網開','Web on') : copy('联网关','聯網關','Web off')].join(' · ')}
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
                  {showCompactSettingsLabel && <span>{copy('选项','選項','Options')}</span>}
                  {currentGenMode !== 'auto' &&
                    (agentWebSearch ||
                      mediaQualityTier === 'economy' ||
                      currentGenMode === 'manual') && (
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
                        {thinkingLevels.map((opt) => {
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
                                  <Sparkles
                                    className="h-3.5 w-3.5 text-accent"
                                    strokeWidth={1.75}
                                  />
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
                                <Check
                                  className="h-3.5 w-3.5 shrink-0 text-accent"
                                  strokeWidth={2}
                                />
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
                      title={`${copy('思考强度','思考強度','Reasoning')} · ${activeThinkingOpt.label} · ${activeThinkingOpt.desc}`}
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
                            : `${copy('思考','思考','Reasoning')} · ${activeThinkingOpt.shortLabel}`}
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
                        {qualityTiers.map((opt) => {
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
                                  <Zap
                                    className="h-3.5 w-3.5 shrink-0 text-ok"
                                    strokeWidth={1.75}
                                  />
                                ) : opt.id === 'quality' ? (
                                  <Gem
                                    className="h-3.5 w-3.5 shrink-0 text-fg-muted"
                                    strokeWidth={1.75}
                                  />
                                ) : (
                                  <Layers
                                    className="h-3.5 w-3.5 shrink-0 text-accent"
                                    strokeWidth={1.75}
                                  />
                                )}
                                <span className="truncate">{opt.label}</span>
                              </span>
                              {isSelected && (
                                <Check
                                  className="h-3.5 w-3.5 shrink-0 text-accent"
                                  strokeWidth={2}
                                />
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
                      title={`${copy('默认选模策略','預設模型選擇','Model selection')} · ${activeMediaTierOpt.label} · ${activeMediaTierOpt.desc}`}
                      className={`inline-flex h-[26px] shrink-0 items-center whitespace-nowrap rounded-full border text-[12px] font-medium transition-colors cursor-pointer ${
                        mediaTierLabelMode === 'icon'
                          ? 'w-[26px] justify-center px-0'
                          : 'gap-1 px-2'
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
                            : `${copy('选模','選模','Model')} · ${activeMediaTierOpt.shortLabel}`}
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
              <Tooltip label={markLabel} shortcut="A">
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
                  aria-label={markLabel}
                  className={`flex h-7 w-7 items-center justify-center rounded-full transition-colors cursor-pointer ${
                    canvasToolMode === 'annotate'
                      ? 'bg-accent-soft text-accent'
                      : 'text-fg-muted hover:bg-control hover:text-fg'
                  }`}
                >
                  <SquareDashedMousePointer className="h-4 w-4" strokeWidth={1.75} />
                </button>
              </Tooltip>

              <Tooltip label={voiceLabel}>
                <button
                  type="button"
                  onClick={toggleDictation}
                  aria-label={voiceLabel}
                  className={`flex h-7 w-7 items-center justify-center rounded-full transition-colors cursor-pointer ${
                    dictating
                      ? 'bg-danger-fill text-white animate-pulse'
                      : 'text-fg-muted hover:bg-control hover:text-fg'
                  }`}
                >
                  <Mic className="h-4 w-4" strokeWidth={1.75} />
                </button>
              </Tooltip>

              {isRunBusy && (
                <Tooltip label={stopLabel}>
                  <button
                    type="button"
                    onClick={onStopActiveRun}
                    aria-label={stopLabel}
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
                      ? replaceWarning
                      : isRunBusy
                        ? copy('发送插话，下一步处理','傳送插話，下一步處理','Send for the next step')
                        : copy('发送 (Enter) · 对话和只读分析也可能产生模型费用',
                          '傳送 (Enter) · 對話和唯讀分析也可能產生模型費用',
                          'Send (Enter) · Chat and read-only analysis may incur model fees')
                  }
                  aria-label={copy('发送', '傳送', 'Send')}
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
