import { NodeActionBounds } from './shared/NodeActionBounds';
import { downloadDocument } from '@/lib/textDownload';
import { readNodeDocument } from '@/lib/mediaFileRules';
import {
  type DragEvent,
  type PointerEvent as ReactPointerEvent,
  memo,
  useEffect,
  useMemo,
  useRef,
  useState,
} from 'react';
import { captureMediaTarget } from './shared/mediaTarget';
import { appendedUploadHistory, uploadVersionInfo } from '@/lib/mediaNodeRules';
import { NodeToolbar, Position, useReactFlow, useStore, type NodeProps } from '@xyflow/react';
import {
  AlignLeft,
  AudioLines,
  Check,
  ChevronDown,
  ChevronRight,
  Clapperboard,
  Copy,
  Download,
  Gauge,
  Sparkles,
  Timer,
  TimerOff,
  Zap,
} from 'lucide-react';
import {
  polishNodePromptApi,
  saveNodeToAssetsApi,
  triggerReceptionRun,
} from '@/api';
import {
  NodeRefPickOverlay,
  useNodeRefPickState,
} from '@/components/canvas/nodes/NodeRefPickOverlay';
import { NodeErrorBanner } from '@/components/canvas/nodes/shared/NodeErrorBanner';
import { RichMarkdownView } from '@/components/canvas/nodes/RichMarkdown';
import {
  NodeBranchMenus,
  NodeFlowHandles,
  NodeSideBranchButtons,
  NodeWireDragOverlay,
} from '@/components/canvas/nodes/shared/NodeBranchingHandles';
import { NodeHeaderBar, NodeLowDetailHeader } from '@/components/canvas/nodes/shared/NodeHeaderBar';
import { NodePinColorMenu, TopBarIconBtn } from '@/components/canvas/nodes/shared/NodePinColorMenu';
import {
  NodeCardWaitingOverlay,
  useNodeApprovalState,
} from '@/components/canvas/nodes/shared/NodeStatusBadges';
import {
  NodeComposerVoiceSendControls,
  NodeContextMenuPortal,
  NodeToolbarCommonActions,
} from '@/components/canvas/nodes/shared/NodeToolbarCommonActions';
import { NodeUpstreamRefStrip } from '@/components/canvas/nodes/shared/NodeUpstreamRefStrip';
import {
  DEFAULT_RIGHT_GENERATE_ITEMS,
  isLowDetailSelector,
  resolveNodePinColors,
  TEXT_LEFT_CONTEXT_ITEMS,
  useIsSingleSelected,
  useNodeSpeechDictation,
  useUpstreamNodeRefs,
} from '@/components/canvas/nodes/shared/nodeConstants';
import { useToolbarViewportLayout } from '@/components/canvas/nodes/shared/useClampedToolbarOffset';
import { useNodeMention } from '@/components/canvas/nodes/shared/useNodeMention';
import { AtMentionMenu } from '@/components/common/AtMentionMenu';
import {
  isAgentProviderConfigured,
  isVolcengineAgentModel,
} from '@/config/agentPreferences';
import {
  getMissingProviderHintForNodeModel,
  isNodeModelProviderConfigured,
  type LlmModelMeta,
  resolveCanonicalNodeModel,
  TEXT_LLM_MODELS,
  TEXT_MODELS,
  TEXT_THINKING_OPTIONS,
  type ThinkingEffort,
} from '@/config/models';
import { useEscapeLayer } from '@/hooks/useEscapeLayer';
import { usePresence } from '@/hooks/usePresence';
import { getTextModelSwitchBlockReason } from '@/lib/connectionValidator';
import { resolveEffectiveGenerationMode } from '@/lib/generationModeSync';
import { useI18n } from '@/lib/i18n';
import { LAYERS } from '@/lib/layers';
import { extractMediaUrlStrings } from '@/lib/mediaParams';
import { validateMediaUploadFile } from '@/lib/mediaTools';
import { resolveViewportFlowRect } from '@/lib/viewportGeometry';
import { useAuthStore } from '@/store/useAuthStore';
import {
  flushPendingNodeMutations,
  runWithoutTemporalHistory,
  useCanvasStore,
} from '@/store/useCanvasStore';
import { useChatStreamStore } from '@/store/useChatStreamStore';
import { usePreferencesStore } from '@/store/usePreferencesStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import type { LumenMediaNode, PinColor, TextCardColor } from '@/types/canvas';

export { TEXT_LLM_MODELS, type ThinkingEffort };

const CARD_SURFACE_STYLES: Record<
  TextCardColor,
  { card: string; swatch: string; label: string }
> = {
  default: {
    card: 'bg-panel',
    swatch: 'bg-panel',
    label: '默认',
  },
  amber: {
    card: 'bg-[#faf5ec] dark:bg-[#1d1915]',
    swatch: 'bg-[#e0a84b]',
    label: '暖黄',
  },
  emerald: {
    card: 'bg-[#eef7f3] dark:bg-[#141d1a]',
    swatch: 'bg-[#4cb88a]',
    label: '薄荷',
  },
  sky: {
    card: 'bg-[#eef4fa] dark:bg-[#141a22]',
    swatch: 'bg-[#6fa0e0]',
    label: '晴蓝',
  },
  violet: {
    card: 'bg-[#f3f1fa] dark:bg-[#191723]',
    swatch: 'bg-[#a493e8]',
    label: '浅紫',
  },
  rose: {
    card: 'bg-[#faf1f4] dark:bg-[#20161b]',
    swatch: 'bg-[#d98aa0]',
    label: '玫粉',
  },
};

const DEFAULT_TEXT_WIDTH = 248;
const DEFAULT_TEXT_HEIGHT = 278;
const ALLOWED_TEXT_REF_MODALITIES = TEXT_LEFT_CONTEXT_ITEMS.map((it) => it.modality);

function ModelAccentIcon({ accent }: { accent: LlmModelMeta['accent'] }) {
  if (accent === 'zap') {
    return <Zap className="h-3.5 w-3.5 shrink-0 text-warn" strokeWidth={1.75} />;
  }
  if (accent === 'deep') {
    return <Sparkles className="h-3.5 w-3.5 shrink-0 text-mod-text" strokeWidth={1.75} />;
  }
  return <Sparkles className="h-3.5 w-3.5 shrink-0 text-accent" strokeWidth={1.75} />;
}

function isEligibleTextDrag(dt: DataTransfer): boolean {
  if (!dt.types.includes('Files')) return false;
  const item = dt.items?.[0];
  if (!item || !item.type) return true;
  const mime = item.type.toLowerCase();
  return (
    mime.startsWith('text/') ||
    mime === 'application/json' ||
    mime === 'text/csv' ||
    mime === 'application/vnd.ms-excel' ||
    mime.includes('markdown') ||
    mime === 'application/octet-stream'
  );
}

function TextMediaNodeComponent({ id, data, selected, dragging }: NodeProps<LumenMediaNode>) {
  const isLowDetail = useStore(isLowDetailSelector);
  const isSingleSelected = useIsSingleSelected(selected);
  const { getZoom } = useReactFlow();
  const [leftBranchOpen, setLeftBranchOpen] = useState(false);
  const [rightBranchOpen, setRightBranchOpen] = useState(false);
  const hasTextMedia = Boolean(data.output?.text?.trim() || data.prompt?.trim());
  const refPick = useNodeRefPickState(id, 'text', hasTextMedia);
  const canEditActiveCanvas = useCanvasStore((s) => s.canEditActiveCanvas);
  const { runtime, status, progress, isWaitingApproval, isBusy, lockedByAgent } =
    useNodeApprovalState(id, Boolean(data.output?.text));
  const toolbarPresence = usePresence(
    isSingleSelected && !leftBranchOpen && !rightBranchOpen && !refPick.active,
    160,
  );
  const canEditTextDictation =
    canEditActiveCanvas &&
    !data.locked &&
    !lockedByAgent &&
    isSingleSelected &&
    !leftBranchOpen &&
    !rightBranchOpen &&
    !refPick.active;
  const bottomComposerPresence = usePresence(canEditTextDictation, 160);
  const isHighlighted = useRuntimeStore((s) => s.highlightedNodeId === id);
  const isFlashing = useRuntimeStore((s) => Boolean(s.flashingNodeIds[id]));
  const setNodeRuntime = useRuntimeStore((s) => s.setNodeRuntime);
  const openFullscreenNode = useRuntimeStore((s) => s.openFullscreenNode);
  const setLocalEditingNodeId = useRuntimeStore((s) => s.setLocalEditingNodeId);
  const showToast = useRuntimeStore((s) => s.showToast);
  const setComposerBanner = useRuntimeStore((s) => s.setComposerBanner);
  const startRefPickSession = useRuntimeStore((s) => s.startRefPickSession);
  const providerStatus = useRuntimeStore((s) => s.providerStatus);
  const openSettingsModal = useRuntimeStore((s) => s.openSettingsModal);

  const updateNodeData = useCanvasStore((s) => s.updateNodeData);
  const persistNodeSize = useCanvasStore((s) => s.persistNodeSize);

  const { t } = useI18n();

  // Resizable dimensions
  const [cardSize, setCardSize] = useState<{ w: number; h: number }>({
    w: data.cardWidth ?? DEFAULT_TEXT_WIDTH,
    h: data.cardHeight ?? DEFAULT_TEXT_HEIGHT,
  });
  const [isResizing, setIsResizing] = useState(false);
  const [isDragOver, setIsDragOver] = useState(false);
  const documentRead = useRef(0);
  const resizeCleanupRef = useRef<(() => void) | null>(null);

  useEffect(() => {
    return () => {
      resizeCleanupRef.current?.();
    };
  }, []);

  useEffect(() => {
    if (isResizing) return;
    setCardSize({
      w: data.cardWidth ?? DEFAULT_TEXT_WIDTH,
      h: data.cardHeight ?? DEFAULT_TEXT_HEIGHT,
    });
  }, [data.cardWidth, data.cardHeight, isResizing]);

  const [reasoningOpen, setReasoningOpen] = useState(false);

  // Composer state
  const [localPrompt, setLocalPrompt] = useState(data.prompt ?? '');
  const [polishing, setPolishing] = useState(false);
  const [prePolishPrompt, setPrePolishPrompt] = useState<string | null>(null);
  const promptDirtyRef = useRef(false);
  const localPromptRef = useRef(data.prompt ?? '');
  const latestServerPromptRef = useRef(data.prompt ?? '');
  localPromptRef.current = localPrompt;
  latestServerPromptRef.current = data.prompt ?? '';

  const setUserPrompt = (next: string) => {
    promptDirtyRef.current = true;
    localPromptRef.current = next;
    setLocalPrompt(next);
  };

  useEffect(() => {
    return () => {
      if (useRuntimeStore.getState().localEditingNodeId === id) {
        useRuntimeStore.getState().setLocalEditingNodeId(null);
      }
      if (promptDirtyRef.current && localPromptRef.current !== latestServerPromptRef.current) {
        promptDirtyRef.current = false;
        void useCanvasStore.getState().updateNodeData(id, { prompt: localPromptRef.current });
      }
    };
  }, [id]);
  const [selectedModel, setSelectedModel] = useState(() =>
    resolveCanonicalNodeModel('text', data.model),
  );
  const [thinkingEffort, setThinkingEffort] = useState<ThinkingEffort>(
    (data.params?.thinking_effort as ThinkingEffort | undefined) ?? 'fast',
  );

  // Popovers & feedback
  const [cardColorOpen, setCardColorOpen] = useState(false);
  const [pinMenuOpen, setPinMenuOpen] = useState(false);
  const [versionMenuOpen, setVersionMenuOpen] = useState(false);
  const [modelMenuOpen, setModelMenuOpen] = useState(false);
  const [thinkingMenuOpen, setThinkingMenuOpen] = useState(false);
  const [ctxMenuPos, setCtxMenuPos] = useState<{ x: number; y: number } | null>(null);
  const [copiedFlag, setCopiedFlag] = useState(false);
  const [savedFlag, setSavedFlag] = useState(false);

  const nodeRootRef = useRef<HTMLDivElement | null>(null);
  const bottomToolbarRef = useRef<HTMLDivElement | null>(null);
  const toolbarLayout = useToolbarViewportLayout(
    bottomComposerPresence.mounted && !dragging,
    bottomToolbarRef,
  );
  const menuPopDirectionCls =
    toolbarLayout.nearTopViewport && !toolbarLayout.nearBottomViewport
      ? 'lumen-anim-popover-tl top-full mt-1.5'
      : 'lumen-anim-popover-up-left bottom-full mb-1.5';
  const ctxMenuRef = useRef<HTMLDivElement | null>(null);
  const promptInputRef = useRef<HTMLTextAreaElement | null>(null);

  const {
    atMatch,
    setAtMatch,
    atActiveIdx,
    setAtActiveIdx,
    mentionCandidates,
    handlePromptChange,
    handlePromptClick,
    handlePromptKeyUp,
    handleMentionKeyDown,
    insertMentionCandidate,
  } = useNodeMention({
    nodeId: id,
    localPrompt,
    setLocalPrompt: setUserPrompt,
    promptInputRef,
    allowedModalities: ALLOWED_TEXT_REF_MODALITIES,
  });

  const { dictating, toggleDictation, stopDictation } = useNodeSpeechDictation({
    getCurrentPrompt: () => localPromptRef.current,
    onTranscript: setUserPrompt,
    focusElement: () => promptInputRef.current?.focus(),
  });

  useEffect(() => {
    if (!canEditTextDictation || isLowDetail) {
      stopDictation({ discardPending: true });
    }
  }, [canEditTextDictation, isLowDetail, stopDictation]);

  useEffect(() => {
    if (document.activeElement !== promptInputRef.current) {
      const serverPrompt = data.prompt ?? '';
      promptDirtyRef.current = false;
      localPromptRef.current = serverPrompt;
      setLocalPrompt(serverPrompt);
    }
  }, [data.prompt]);

  useEffect(() => {
    setSelectedModel(resolveCanonicalNodeModel('text', data.model));
  }, [data.model]);

  useEffect(() => {
    setThinkingEffort(
      TEXT_THINKING_OPTIONS.some((opt) => opt.id === data.params?.thinking_effort)
        ? (data.params?.thinking_effort as ThinkingEffort)
        : 'fast',
    );
  }, [data.params]);

  useEffect(() => {
    if (!isSingleSelected || data.locked || lockedByAgent) {
      setCardColorOpen(false);
      setPinMenuOpen(false);
      setModelMenuOpen(false);
      setThinkingMenuOpen(false);
      setAtMatch(null);
    }
  }, [isSingleSelected, data.locked, lockedByAgent, setAtMatch]);

  const anyMenuOpen =
    cardColorOpen ||
    pinMenuOpen ||
    versionMenuOpen ||
    modelMenuOpen ||
    thinkingMenuOpen ||
    Boolean(atMatch && mentionCandidates.length > 0) ||
    leftBranchOpen ||
    rightBranchOpen ||
    Boolean(ctxMenuPos);

  useEscapeLayer(
    anyMenuOpen,
    () => {
      setCardColorOpen(false);
      setPinMenuOpen(false);
      setVersionMenuOpen(false);
      setModelMenuOpen(false);
      setThinkingMenuOpen(false);
      setAtMatch(null);
      setLeftBranchOpen(false);
      setRightBranchOpen(false);
      setCtxMenuPos(null);
    },
    LAYERS.INLINE_POPOVER,
  );

  useEffect(() => {
    if (!anyMenuOpen) return;
    const onDown = (e: PointerEvent) => {
      const target = e.target as HTMLElement | null;
      if (!target) return;
      if (ctxMenuRef.current?.contains(target)) return;
      const popEl = target.closest?.('[data-lumen-popover]') as HTMLElement | null;
      const branchBtnEl = target.closest?.('[data-lumen-branch-btn]') as HTMLElement | null;
      const branchSide = branchBtnEl?.getAttribute('data-lumen-branch-btn');
      const insideKey =
        popEl?.getAttribute('data-lumen-popover') ??
        (branchSide ? `${branchSide}-branch` : null);
      const popNode =
        popEl?.getAttribute('data-lumen-popover-node') ??
        branchBtnEl?.getAttribute('data-lumen-branch-node');
      const sameNodeBranch = !popNode || popNode === id;
      if (insideKey !== 'card-color') setCardColorOpen(false);
      if (insideKey !== 'pin') setPinMenuOpen(false);
      if (insideKey !== 'version') setVersionMenuOpen(false);
      if (insideKey !== 'model') setModelMenuOpen(false);
      if (insideKey !== 'thinking') setThinkingMenuOpen(false);
      if (insideKey !== 'at-ref') setAtMatch(null);
      if (insideKey !== 'left-branch' || !sameNodeBranch) setLeftBranchOpen(false);
      if (insideKey !== 'right-branch' || !sameNodeBranch) setRightBranchOpen(false);
      setCtxMenuPos(null);
    };
    window.addEventListener('pointerdown', onDown, true);
    return () => {
      window.removeEventListener('pointerdown', onDown, true);
    };
  }, [anyMenuOpen, id, setAtMatch]);

  const isLocked = Boolean(data.locked);
  const canMutateNode = canEditActiveCanvas && !isLocked && !lockedByAgent;
  const cardColor: TextCardColor = data.cardColor ?? 'default';
  const surface = CARD_SURFACE_STYLES[cardColor] || CARD_SURFACE_STYLES.default;
  const pinColors = resolveNodePinColors(data);
  const versions = data.output?.versions ?? [];
  const rawOutputMeta = data.output as Record<string, unknown> | undefined;
  const versionsCount =
    typeof rawOutputMeta?.versions_count === 'number' ? rawOutputMeta.versions_count : undefined;
  const versionsTrimmed = Boolean(rawOutputMeta?.versions_trimmed);
  const activeVersion = data.output?.active_version ?? versions.length;
  const hasContent = Boolean(data.output?.text?.trim());

  const activeModelMeta =
    TEXT_MODELS.find((m) => m.id === selectedModel) ?? TEXT_MODELS[0];
  const activeThinkingMeta =
    TEXT_THINKING_OPTIONS.find((opt) => opt.id === thinkingEffort) ?? TEXT_THINKING_OPTIONS[1];

  const upstreamRefs = useUpstreamNodeRefs(id, isSingleSelected);
  const textMediaRefs = useMemo(
    () => ({
      hasImageRef:
        upstreamRefs.some((r) => r.modality === 'image') ||
        extractMediaUrlStrings(data.params?.reference_images).length > 0 ||
        extractMediaUrlStrings(data.params?.reference_image_url).length > 0 ||
        extractMediaUrlStrings(data.params?.image_url).length > 0,
      hasVideoRef:
        upstreamRefs.some((r) => r.modality === 'video') ||
        extractMediaUrlStrings(data.params?.reference_videos).length > 0 ||
        extractMediaUrlStrings(data.params?.reference_video_url).length > 0,
      hasAudioRef:
        upstreamRefs.some((r) => r.modality === 'audio') ||
        extractMediaUrlStrings(data.params?.reference_audios).length > 0 ||
        extractMediaUrlStrings(data.params?.reference_audio_urls).length > 0 ||
        extractMediaUrlStrings(data.params?.reference_audio_url).length > 0,
    }),
    [upstreamRefs, data.params],
  );

  // Bottom-right curved arc resize drag
  const handleResizePointerDown = (e: ReactPointerEvent<HTMLDivElement>) => {
    if (!canEditActiveCanvas || isLocked || lockedByAgent) return;
    e.stopPropagation();
    e.preventDefault();
    resizeCleanupRef.current?.();
    const startX = e.clientX;
    const startY = e.clientY;
    const startW = cardSize.w;
    const startH = cardSize.h;
    const zoom = Math.max(0.15, getZoom());
    let latestW = startW;
    let latestH = startH;
    let finished = false;

    setIsResizing(true);

    const onMove = (ev: PointerEvent) => {
      latestW = Math.round(Math.max(220, Math.min(760, startW + (ev.clientX - startX) / zoom)));
      latestH = Math.round(Math.max(168, Math.min(800, startH + (ev.clientY - startY) / zoom)));
      setCardSize({ w: latestW, h: latestH });
    };
    const cleanup = () => {
      window.removeEventListener('pointermove', onMove);
      window.removeEventListener('pointerup', onFinish);
      window.removeEventListener('pointercancel', onFinish);
      resizeCleanupRef.current = null;
    };
    const onFinish = () => {
      if (finished) return;
      finished = true;
      cleanup();
      setIsResizing(false);
      persistNodeSize(id, latestW, latestH);
    };
    resizeCleanupRef.current = cleanup;
    window.addEventListener('pointermove', onMove);
    window.addEventListener('pointerup', onFinish);
    window.addEventListener('pointercancel', onFinish);
  };

  const handleTogglePinColor = (c: Exclude<PinColor, null>) => {
    const next = pinColors.includes(c)
      ? pinColors.filter((x) => x !== c)
      : [...pinColors, c];
    updateNodeData(id, { pinColors: next });
  };

  const handleCopyAll = async () => {
    const textToCopy = data.output?.text || localPrompt || '';
    if (!textToCopy.trim()) {
      setComposerBanner({ kind: 'error', text: '当前文本节点暂无内容可复制' });
      return;
    }
    try {
      if (!navigator.clipboard?.writeText) {
        throw new Error('Clipboard unavailable');
      }
      await navigator.clipboard.writeText(textToCopy);
      setCopiedFlag(true);
      window.setTimeout(() => setCopiedFlag(false), 1600);
      setComposerBanner({ kind: 'delivered', agentText: '已复制全部文本到剪贴板' });
    } catch {
      showToast('复制失败，请检查浏览器剪贴板权限', 'warning');
    }
  };

  const handleSaveAsset = async () => {
    setCtxMenuPos(null);
    try {
      await saveNodeToAssetsApi(id);
      useRuntimeStore.getState().bumpLibraryRefresh('assets');
      setSavedFlag(true);
      window.setTimeout(() => setSavedFlag(false), 1800);
      showToast('已保存到素材库', 'success');
      setComposerBanner({ kind: 'delivered', agentText: '已保存到素材库 (按 L 可随时复用)' });
    } catch (err) {
      const msg = err instanceof Error ? err.message : '保存失败';
      showToast(msg, 'warning');
      setComposerBanner({
        kind: 'error',
        text: msg,
      });
    }
  };

  const handleSelectModel = (modelId: string) => {
    const curStatus = useRuntimeStore.getState().providerStatus;
    const blockReason =
      modelId === selectedModel
        ? null
        : getTextModelSwitchBlockReason(modelId, textMediaRefs, curStatus);
    if (blockReason) {
      showToast(`无法切换模型：${blockReason}`, 'warning');
      return;
    }
    if (curStatus.loaded && !isNodeModelProviderConfigured('text', modelId, curStatus)) {
      setModelMenuOpen(false);
      showToast(getMissingProviderHintForNodeModel('text', modelId), 'info');
      openSettingsModal(true, 'providers');
      return;
    }
    setSelectedModel(modelId);
    setModelMenuOpen(false);
    updateNodeData(id, { model: modelId });
  };

  const handleSelectThinking = (effort: ThinkingEffort) => {
    setThinkingEffort(effort);
    setThinkingMenuOpen(false);
    updateNodeData(id, {
      params: { ...(data.params ?? {}), thinking_effort: effort },
    });
  };

  const handleRunGenerate = async () => {
    if (!canEditActiveCanvas || data.locked || lockedByAgent) return;
    const target = captureMediaTarget(id);
    stopDictation({ discardPending: true });
    const promptToRun = localPrompt.trim();
    if (!promptToRun || isBusy) return;
    const curStatus = useRuntimeStore.getState().providerStatus;
    if (curStatus.loaded && !isNodeModelProviderConfigured('text', selectedModel, curStatus)) {
      showToast(getMissingProviderHintForNodeModel('text', selectedModel), 'info');
      openSettingsModal(true, 'providers');
      return;
    }
    const cleanParams: Record<string, unknown> = {
      thinking_effort: thinkingEffort,
    };
    if (data.params?.system_prompt) {
      cleanParams.system_prompt = data.params.system_prompt;
    }
    setNodeRuntime(id, {
      status: 'generating',
      progress: 15,
      message: t.canvas.directGenerating,
    });
    try {
      promptDirtyRef.current = false;
      await target.submit({
        executionMode: 'manual',
        prompt: promptToRun,
        model: selectedModel,
        params: cleanParams,
      }, promptToRun, selectedModel, cleanParams);
    } catch (err) {
      if (!target.canReportError()) return;
      const msg = err instanceof Error ? err.message : '生成失败';
      setNodeRuntime(id, {
        status: 'failed',
        progress: 0,
        message: msg,
      });
      setComposerBanner({ kind: 'error', text: msg });
    }
  };

  const handleDropFileOnNode = async (e: DragEvent<HTMLDivElement>) => {
    setIsDragOver(false);
    if (!canEditActiveCanvas || isLocked || lockedByAgent || isBusy) return;
    const file = e.dataTransfer.files?.[0];
    if (!file) return;
    const check = validateMediaUploadFile(file);
    if (check.modality !== 'text') {
      return;
    }
    e.preventDefault();
    e.stopPropagation();
    if (!check.ok) {
      const msg = check.error || '文件格式不支持';
      showToast(msg, 'warning');
      setComposerBanner({ kind: 'error', text: msg });
      return;
    }
    const target = captureMediaTarget(id);
    const selection = ++documentRead.current;
    try {
      const rawText = await readNodeDocument(file);
      if (selection !== documentRead.current) return;
      const latest = target.editable();
      if (!latest) return;
      const curOutput = latest.data.output;
      const history = uploadVersionInfo(curOutput, data.output);
      const newVerItem = {
        version: history.nextVer,
        source: 'upload',
        is_uploaded: true,
        prompt: `本地导入: ${file.name}`,
        created_at: new Date().toISOString(),
        text: rawText,
      };
      const title = latest.data.title;
      const saved = await target.save({
        title:
          title !== data.title || (title && title !== 'Text' && title !== '文本')
            ? title
            : file.name.replace(/\.[^.]+$/, '').slice(0, 32) || file.name.slice(0, 32),
        params: { ...latest.data.params, source: 'upload', is_uploaded: true },
        output: {
          source: 'upload',
          is_uploaded: true,
          text: rawText,
          ...appendedUploadHistory(curOutput, history, newVerItem),
        },
      });
      if (!saved || selection !== documentRead.current) return;
      setNodeRuntime(id, { status: 'done', progress: 100, message: '' });
      showToast(`已导入文档「${file.name}」`, 'success');
    } catch (err) {
      if (selection !== documentRead.current || !target.canReportError()) return;
      const msg = err instanceof Error ? err.message : '读取文本文件失败';
      setNodeRuntime(id, {
        status: 'failed',
        progress: 0,
        message: msg,
      });
      setComposerBanner({ kind: 'error', text: msg });
    }
  };

  const handleSplitIntoStoryboardFlow = async () => {
    setCtxMenuPos(null);
    const canvasStore = useCanvasStore.getState();
    const runtime = useRuntimeStore.getState();
    if (!canvasStore.canEditActiveCanvas || !canvasStore.activeCanvasId) {
      showToast('当前画布为只读浏览模式', 'warning');
      return;
    }
    const { agentModel } = usePreferencesStore.getState();
    if (
      !runtime.providerStatus.loaded ||
      !isAgentProviderConfigured(agentModel, runtime.providerStatus)
    ) {
      showToast(
        isVolcengineAgentModel(agentModel)
          ? '请先在设置中配置火山方舟 API Key'
          : '请先在设置中配置 DeepSeek API Key',
        'info',
      );
      runtime.openSettingsModal(true, 'providers');
      return;
    }

    const originCanvasId = canvasStore.activeCanvasId;
    const promptText = `请基于文本节点 [@${data.title || '文本'}] 的剧本内容，在右侧自动拆解并排布相连的分镜工作流（含角色设定锚点、分镜画面/视频节点及旁白配音节点）。`;
    const receptionThread =
      canvasStore.threads.find((th) => th.role === 'reception_desk') ?? canvasStore.threads[0];
    const hasValidActiveThread = Boolean(
      canvasStore.activeThreadId &&
        canvasStore.threads.some((th) => th.id === canvasStore.activeThreadId),
    );
    const targetTid =
      (hasValidActiveThread ? canvasStore.activeThreadId : null) || receptionThread?.id || '';
    const tempMsgId = `msg_sb_${Date.now()}_${Math.random().toString(36).slice(2, 6)}`;
    const threadRun = targetTid ? runtime.activeRunsByThread[targetTid] : undefined;
    const isThreadRunLive = Boolean(
      threadRun?.status &&
        threadRun.status !== 'completed' &&
        threadRun.status !== 'failed' &&
        threadRun.status !== 'cancelled' &&
        threadRun.status !== 'stopped',
    );
    const hasLiveRunOnThread =
      Boolean(targetTid && useChatStreamStore.getState().streamingByThread[targetTid]?.runId) ||
      isThreadRunLive;

    if (targetTid) {
      runtime.appendThreadMessage(targetTid, {
        id: tempMsgId,
        role: 'user',
        content: promptText,
        isOptimistic: true,
        selectedNodeIds: [id],
        createdAt: new Date().toISOString(),
      });
      if (!hasLiveRunOnThread) {
        runtime.startThreadStreaming(targetTid, 'pending');
      }
    }

    canvasStore.setReceptionOpen(true);

    try {
      await flushPendingNodeMutations();
      if (useCanvasStore.getState().activeCanvasId !== originCanvasId) return;
      const freshCanvas = useCanvasStore.getState();
      const generationMode = resolveEffectiveGenerationMode(
        freshCanvas.canvasSettings.generation_mode,
        useAuthStore.getState().user?.preferences?.generation_mode,
        usePreferencesStore.getState().generationMode,
      );
      const res = await triggerReceptionRun(originCanvasId, promptText, {
        threadId: targetTid || undefined,
        selectedNodeIds: [id],
        generationMode,
        viewportRect: resolveViewportFlowRect(),
      });
      if (useCanvasStore.getState().activeCanvasId !== originCanvasId) return;
      const resolvedTid = res.thread_id || targetTid;
      if (resolvedTid) {
        canvasStore.setActiveThreadId(resolvedTid);
      }
      if (resolvedTid && res.message_id) {
        runtime.reconcileUserMessageId(resolvedTid, tempMsgId, res.message_id);
      }
      if (res.status === 'queued') {
        if (!hasLiveRunOnThread) {
          if (targetTid) {
            runtime.clearThreadStreaming(targetTid, 'pending');
          }
          if (resolvedTid && resolvedTid !== targetTid) {
            runtime.clearThreadStreaming(resolvedTid, 'pending');
          }
        }
        showToast('已加入 Agent 队列，将在下一步拆解分镜工作流', 'info');
        setComposerBanner({ kind: 'delivered', agentText: '已排队，将在下一步自动拆解分镜工作流' });
      } else {
        if (resolvedTid && res.run_id) {
          runtime.startThreadStreaming(resolvedTid, res.run_id);
        }
        runtime.setActiveRun(res.run_id, res.status, resolvedTid || undefined);
        setComposerBanner({
          kind: 'delivered',
          agentText: 'Agent 正在基于该剧本文本拆解相连的分镜工作流...',
        });
      }
    } catch (err) {
      if (useCanvasStore.getState().activeCanvasId !== originCanvasId) return;
      if (targetTid) {
        runtime.removeThreadMessage(targetTid, tempMsgId);
        if (!hasLiveRunOnThread) {
          runtime.clearThreadStreaming(targetTid, 'pending');
        }
      }
      const msg = err instanceof Error ? err.message : '拆解分镜工作流失败';
      showToast(msg, 'warning');
      setComposerBanner({ kind: 'error', text: msg });
    }
  };

  const handleConvertToVoiceoverNode = async () => {
    setCtxMenuPos(null);
    const canvasStore = useCanvasStore.getState();
    const runtime = useRuntimeStore.getState();
    if (!canvasStore.canEditActiveCanvas) {
      showToast('当前画布为只读浏览模式', 'warning');
      return;
    }

    const rawScript = String(data.output?.text || localPrompt || '');
    const cleanedDialogue = rawScript
      .replace(/```[\s\S]*?```/g, '')
      .replace(/^#{1,6}\s+/gm, '')
      .replace(/^>\s?/gm, '')
      .replace(/^\s*(?:[-*+]|\d+[.)、])\s+/gm, '')
      .replace(/^\s*---+\s*$/gm, '')
      .replace(/\[([^\]]+)\]\([^)]+\)/g, '$1')
      .replace(/(\*\*|__|\*|_|~~|`)/g, '')
      .replace(/\n{3,}/g, '\n\n')
      .trim();

    if (!cleanedDialogue) {
      showToast('当前文本节点暂无可提取的台词内容', 'warning');
      return;
    }

    const newAudioId = canvasStore.branchDownstreamNode(id, 'audio');
    if (!newAudioId) return;

    await updateNodeData(newAudioId, {
      title: `${data.title || '脚本'} · 配音`,
      prompt: cleanedDialogue,
      params: {
        purpose: 'voice',
        subtitles: true,
        format: 'wav',
        speed_ratio: 1.0,
        volume_ratio: 1.0,
        pitch: 0,
      },
    });

    runWithoutTemporalHistory(() => {
      useCanvasStore.setState((s) => ({
        nodes: s.nodes.map((n) => ({ ...n, selected: n.id === newAudioId })),
      }));
    });
    runtime.pulseHighlightNode(newAudioId);
    runtime.requestViewportFocus({ nodeIds: [newAudioId], highlight: true, ts: Date.now() });
    showToast('已提取脚本正文创建配音节点，选择音色点击生成即可合成语音与字幕', 'success');
  };

  const ctxMenuPortal = ctxMenuPos ? (
    <NodeContextMenuPortal
      nodeId={id}
      ctxMenuRef={ctxMenuRef}
      ctxMenuPos={ctxMenuPos}
      onClose={() => setCtxMenuPos(null)}
      hasContent={hasContent}
      locked={data.locked}
      lockedByAgent={lockedByAgent}
      onSaveAsset={() => void handleSaveAsset()}
      maxBottomReserve={hasContent ? 420 : 240}
      customContentActions={
        canEditActiveCanvas && hasContent ? (
          <>
            <button
              type="button"
              onClick={() => void handleSplitIntoStoryboardFlow()}
              className="flex w-full items-center gap-2.5 rounded-[8px] px-3 py-2 text-left font-medium transition-colors duration-100 hover:bg-control cursor-pointer"
            >
              <Clapperboard className="h-4 w-4 shrink-0 text-fg-muted" strokeWidth={1.75} />
              <span>拆解为分镜工作流</span>
            </button>
            <button
              type="button"
              onClick={() => void handleConvertToVoiceoverNode()}
              className="flex w-full items-center gap-2.5 rounded-[8px] px-3 py-2 text-left font-medium transition-colors duration-100 hover:bg-control cursor-pointer"
            >
              <AudioLines className="h-4 w-4 shrink-0 text-fg-muted" strokeWidth={1.75} />
              <span>转为配音节点</span>
            </button>
          </>
        ) : undefined
      }
    />
  ) : null;

  // Low-zoom LOD card — bold high-contrast title + 3-line readable excerpt preview
  if (
    isLowDetail &&
    !toolbarPresence.mounted &&
    !bottomComposerPresence.mounted &&
    !leftBranchOpen &&
    !rightBranchOpen
  ) {
    const lodExcerpt = String(data.output?.text || data.prompt || '')
      .replace(/```[\s\S]*?```/g, ' ')
      .replace(/^#{1,6}\s+/gm, '')
      .replace(/\[([^\]]+)\]\([^)]+\)/g, '$1')
      .replace(/[*_~`>#-]+/g, ' ')
      .replace(/\s+/g, ' ')
      .trim();
    return (
      <div
        ref={nodeRootRef}
        style={{ width: cardSize.w, height: cardSize.h }}
        onContextMenu={(e) => {
          e.preventDefault();
          e.stopPropagation();
          if (refPick.active) return;
          setCtxMenuPos({ x: e.clientX, y: e.clientY });
        }}
        className={`lumen-node-card relative flex flex-col justify-between rounded-[12px] border border-line-strong/80 p-4 text-left shadow-lm-sm ${surface.card} ${
          refPick.isIneligible ? 'opacity-30 grayscale-[35%]' : ''
        }`}
      >
        <NodeFlowHandles />
        <NodeLowDetailHeader
          status={status}
          waiting={isWaitingApproval}
          Icon={AlignLeft}
          modality="text"
          title={data.title}
          defaultTitle="Text"
        />
        <div className="min-w-0 w-full">
          <div className="flex items-center gap-2 border-b border-line/80 pb-2">
            <AlignLeft className="h-4 w-4 shrink-0 text-mod-text" strokeWidth={2.1} />
            <span className="min-w-0 flex-1 truncate text-[15px] font-bold leading-snug text-fg">
              {data.title || 'Text'}
            </span>
          </div>
          {lodExcerpt ? (
            <p className="mt-2.5 line-clamp-3 w-full text-[13px] font-medium leading-relaxed text-fg/85">
              {lodExcerpt}
            </p>
          ) : (
            <p className="mt-2.5 text-[12px] font-medium text-fg-muted">暂无文本内容</p>
          )}
        </div>
        <NodeRefPickOverlay state={refPick} />
        {ctxMenuPortal}
      </div>
    );
  }

  return (
    <div
      ref={nodeRootRef}
      onClick={() => {
        if (ctxMenuPos) setCtxMenuPos(null);
      }}
      className="group relative flex flex-col"
    >
      {/* Top Action Bar (conditionally mounted with explicit isVisible) */}
      {toolbarPresence.mounted && !dragging && (
        <NodeToolbar
          isVisible
          position={Position.Top}
          align="center"
          offset={34}
          style={{ zIndex: 1020 }}
          className="lumen-node-hover-ui nodrag nopan"
        >
          <NodeActionBounds>
        <div
          onPointerDown={(e) => e.stopPropagation()}
          onClick={(e) => e.stopPropagation()}
          className={`flex origin-bottom items-center gap-0.5 rounded-[10px] border border-line-strong bg-elevated/95 p-1 shadow-lm-md backdrop-blur-md transition-[opacity,translate,scale] ${
            toolbarPresence.active
              ? 'translate-y-0 scale-100 opacity-100 duration-180'
              : 'pointer-events-none translate-y-1 scale-[0.98] opacity-0 duration-120'
          }`}
        >
          {canMutateNode && (
            <>
              {/* 1. Background Color Swatch */}
              <div data-lumen-popover="card-color" className="relative flex items-center">
                <TopBarIconBtn
                  label="卡片底色"
                  active={cardColorOpen}
                  hideTooltip={cardColorOpen}
                  onClick={() => {
                    setCardColorOpen((v) => !v);
                    setPinMenuOpen(false);
                  }}
                >
                  <span
                    className={`h-3.5 w-3.5 rounded-full border border-line-strong ${surface.swatch}`}
                  />
                </TopBarIconBtn>

                {cardColorOpen && (
                  <div className="absolute bottom-full left-1/2 z-50 mb-2 -translate-x-1/2">
                    <div className="lumen-anim-popover-up flex items-center gap-1.5 rounded-[8px] border border-line-strong bg-elevated px-2.5 py-1.5 shadow-lm-md">
                      {(Object.keys(CARD_SURFACE_STYLES) as TextCardColor[]).map((ck) => {
                        const sw = CARD_SURFACE_STYLES[ck];
                        const isCurr = cardColor === ck;
                        return (
                          <button
                            key={ck}
                            type="button"
                            title={sw.label}
                            onClick={(e) => {
                              e.stopPropagation();
                              updateNodeData(id, { cardColor: ck });
                              setCardColorOpen(false);
                            }}
                            className={`flex h-4 w-4 items-center justify-center rounded-full border border-line-strong transition-transform hover:scale-110 cursor-pointer ${sw.swatch} ${
                              isCurr ? 'ring-2 ring-fg ring-offset-1 ring-offset-elevated' : ''
                            }`}
                          >
                            {isCurr && (
                              <Check
                                className={`h-2.5 w-2.5 ${
                                  ck === 'default' ? 'text-fg' : 'text-[#15171b]'
                                }`}
                                strokeWidth={2.2}
                              />
                            )}
                          </button>
                        );
                      })}
                    </div>
                  </div>
                )}
              </div>

              <span className="mx-0.5 h-4 w-px bg-line" />
            </>
          )}

          {canEditActiveCanvas && hasContent && (
            <>
              <TopBarIconBtn
                label="拆解为分镜工作流"
                onClick={() => void handleSplitIntoStoryboardFlow()}
              >
                <Clapperboard className="h-3.5 w-3.5" strokeWidth={1.75} />
              </TopBarIconBtn>
              <TopBarIconBtn
                label="转为配音节点"
                onClick={() => void handleConvertToVoiceoverNode()}
              >
                <AudioLines className="h-3.5 w-3.5" strokeWidth={1.75} />
              </TopBarIconBtn>
              <span className="mx-0.5 h-4 w-px bg-line" />
            </>
          )}

          {canEditActiveCanvas && !lockedByAgent && (
            <>
              {/* 2. PIN */}
              <NodePinColorMenu
                pinColors={pinColors}
                pinMenuOpen={pinMenuOpen}
                onToggleMenu={() => {
                  setPinMenuOpen((v) => !v);
                  setCardColorOpen(false);
                }}
                onToggleColor={handleTogglePinColor}
                onClearColors={() => {
                  updateNodeData(id, { pinColors: [] });
                  setPinMenuOpen(false);
                }}
              />
              <span className="mx-0.5 h-4 w-px bg-line" />
            </>
          )}

          {/* 3. Copy All */}
          <TopBarIconBtn
            label={copiedFlag ? '已复制' : '复制全文'}
            active={copiedFlag}
            onClick={handleCopyAll}
          >
            {copiedFlag ? (
              <Check className="h-3.5 w-3.5 text-ok" strokeWidth={1.75} />
            ) : (
              <Copy className="h-3.5 w-3.5" strokeWidth={1.75} />
            )}
          </TopBarIconBtn>

          <TopBarIconBtn
            label="下载文本"
            onClick={() => {
              const content = data.output?.text || localPrompt || '';
              if (!content.trim()) return showToast('当前文本节点暂无内容可下载', 'warning');
              try {
                downloadDocument(data.title, content);
              } catch {
                showToast('下载失败，请检查浏览器下载权限', 'warning');
              }
            }}
          >
            <Download className="h-3.5 w-3.5" strokeWidth={1.75} />
          </TopBarIconBtn>

          {/* 4 & 5. Save to Asset Library + Fullscreen View */}
          <NodeToolbarCommonActions
            savedFlag={savedFlag}
            onSaveAsset={() => void handleSaveAsset()}
            onFullscreen={() => openFullscreenNode(id, canEditActiveCanvas && !isLocked && !lockedByAgent)}
            fullscreenLabel={
              canEditActiveCanvas && !isLocked && !lockedByAgent ? '全屏编辑' : '全屏查看'
            }
          />
        </div>
        </NodeActionBounds>
        </NodeToolbar>
      )}

      {/* External Header Row Above Card */}
      <NodeHeaderBar
        nodeId={id}
        title={data.title}
        defaultTitle="Text"
        Icon={AlignLeft}
        modality="text"
        isSingleSelected={isSingleSelected}
        pinColors={pinColors}
        locked={data.locked}
        lockedByAgent={lockedByAgent}
        agentName={data.agentName}
        agentColor={data.agentColor}
        isWaitingApproval={isWaitingApproval}
        isBusy={isBusy}
        gracefulLanding={runtime?.gracefulLanding}
        progress={progress}
        status={status}
        versions={versions}
        versionsCount={versionsCount}
        versionsTrimmed={versionsTrimmed}
        activeVersion={activeVersion}
        versionMenuOpen={versionMenuOpen}
        setVersionMenuOpen={setVersionMenuOpen}
        onContextMenu={(e) => {
          e.preventDefault();
          e.stopPropagation();
          if (refPick.active) return;
          setCtxMenuPos({ x: e.clientX, y: e.clientY });
        }}
        renderVersionContent={(v) => (
          <span className="truncate">
            v{v.version} · {(v.prompt || '版本').slice(0, 10)}
          </span>
        )}
      />

      {/* Left & Right Branching Menus */}
      <NodeBranchMenus
        nodeId={id}
        leftBranchOpen={leftBranchOpen}
        setLeftBranchOpen={setLeftBranchOpen}
        rightBranchOpen={rightBranchOpen}
        setRightBranchOpen={setRightBranchOpen}
        leftItems={TEXT_LEFT_CONTEXT_ITEMS}
        rightItems={DEFAULT_RIGHT_GENERATE_ITEMS}
      />

      {/* Main Text Card */}
      <div className="relative">
        <NodeSideBranchButtons
          nodeId={id}
          selected={selected}
          isSingleSelected={isSingleSelected}
          leftBranchOpen={leftBranchOpen}
          setLeftBranchOpen={setLeftBranchOpen}
          rightBranchOpen={rightBranchOpen}
          setRightBranchOpen={setRightBranchOpen}
          hideLeftBranch={isLocked || lockedByAgent || status === 'generating'}
        />

        <div
          style={{ width: cardSize.w, height: cardSize.h }}
          onContextMenu={(e) => {
            e.preventDefault();
            e.stopPropagation();
            if (refPick.active) return;
            setCtxMenuPos({ x: e.clientX, y: e.clientY });
          }}
          onDragOver={(e) => {
            if (
              canEditActiveCanvas &&
              !isLocked &&
              !lockedByAgent &&
              !isBusy &&
              isEligibleTextDrag(e.dataTransfer)
            ) {
              e.preventDefault();
              e.dataTransfer.dropEffect = 'copy';
              if (!isDragOver) setIsDragOver(true);
            } else if (isDragOver) {
              setIsDragOver(false);
            }
          }}
          onDragLeave={(e) => {
            if (!e.currentTarget.contains(e.relatedTarget as Node | null)) {
              setIsDragOver(false);
            }
          }}
          onDrop={(e) => void handleDropFileOnNode(e)}
          onDoubleClick={(e) => {
            if (refPick.active) return;
            e.stopPropagation();
            if (!canEditActiveCanvas || isLocked || lockedByAgent) {
              if (hasContent) openFullscreenNode(id, false);
              return;
            }
            openFullscreenNode(id, true);
          }}
          className={`lumen-node-card relative flex flex-col overflow-hidden rounded-[12px] border border-line p-3.5 shadow-lm-sm transition-[border-color,background-color,opacity] duration-150 group-hover:border-line-strong ${surface.card} ${
            isBusy ? 'lumen-gen-shimmer' : ''
          } ${isHighlighted ? '!border-accent' : ''} ${
            isDragOver && canEditActiveCanvas && !isLocked && !lockedByAgent && !isBusy
              ? 'ring-2 ring-accent !border-accent'
              : lockedByAgent
                ? 'ring-2 ring-warn/45'
                : ''
          } ${isFlashing ? 'lumen-agent-flash' : ''} ${
            refPick.isIneligible ? 'opacity-30 grayscale-[35%]' : ''
          }`}
        >
          {isBusy && (
            <div
              style={{ width: `${Math.max(8, progress)}%` }}
              className="lumen-brand-bar pointer-events-none absolute top-0 left-0 z-30 h-[2px] transition-[width] duration-300"
            />
          )}
          <NodeRefPickOverlay state={refPick} />
          <NodeWireDragOverlay nodeId={id} />
          {isWaitingApproval && <NodeCardWaitingOverlay hasContent={hasContent} />}

          {hasContent ? (
            <div className="nowheel flex h-full flex-col gap-2 overflow-y-auto pr-0.5">
              {rawOutputMeta?.incomplete === true && (
                <div className="text-warn text-[11px]">输出达到长度上限，已保留部分正文</div>
              )}
              {data.output?.reasoning && (
                <div className="nodrag rounded-[8px] border border-line bg-black/[0.04] px-2.5 py-1.5 text-[11px] dark:bg-white/[0.05]">
                  <button
                    type="button"
                    onClick={(e) => {
                      e.stopPropagation();
                      setReasoningOpen((v) => !v);
                    }}
                    className="flex w-full items-center gap-1 text-left font-medium text-fg-muted hover:text-fg cursor-pointer"
                  >
                    {reasoningOpen ? (
                      <ChevronDown className="h-3 w-3 shrink-0" strokeWidth={1.75} />
                    ) : (
                      <ChevronRight className="h-3 w-3 shrink-0" strokeWidth={1.75} />
                    )}
                    <span>思考过程</span>
                  </button>
                  {reasoningOpen && (
                    <p className="mt-1.5 leading-relaxed whitespace-pre-wrap text-fg-muted">
                      {data.output.reasoning}
                    </p>
                  )}
                </div>
              )}
              <RichMarkdownView text={data.output?.text || ''} className="flex-1" />
              {isBusy &&
                ((status === 'generating' || status === 'queued') && runtime?.gracefulLanding ? (
                  <div
                    title={runtime?.message}
                    className="mt-auto flex items-center justify-between gap-2 border-t border-line pt-1.5 text-[11px]"
                  >
                    <span className="inline-flex max-w-full items-center gap-1.5 rounded-[6px] border border-warn/35 bg-warn/12 px-2 py-0.5 font-medium text-amber-800 dark:text-warn">
                      <span className="h-1.5 w-1.5 shrink-0 rounded-full bg-warn animate-pulse" />
                      <span className="truncate">收尾落盘中（已停后续）</span>
                    </span>
                  </div>
                ) : (
                  <div className="mt-auto flex items-center justify-between gap-2 border-t border-line pt-1.5 text-[11px] tabular-nums text-fg-muted">
                    <span className="truncate">{runtime?.message || '正在生成内容'}</span>
                    <span className="shrink-0 font-medium text-accent">
                      生成中 {progress > 0 && `${progress}%`}
                    </span>
                  </div>
                ))}
            </div>
          ) : (
            <div className="flex h-full flex-col justify-between select-none">
              <span className="text-[13px] text-fg-faint">
                {canEditActiveCanvas ? '双击进入全屏编辑器，或在下方输入提示词生成' : '暂无文本内容'}
              </span>
              {isBusy &&
                ((status === 'generating' || status === 'queued') && runtime?.gracefulLanding ? (
                  <div
                    title={runtime?.message}
                    className="inline-flex max-w-full self-start items-center gap-1.5 rounded-[6px] border border-warn/35 bg-warn/12 px-2 py-0.5 text-[11px] font-medium text-amber-800 dark:text-warn"
                  >
                    <span className="h-1.5 w-1.5 shrink-0 rounded-full bg-warn animate-pulse" />
                    <span className="truncate">收尾落盘中（已停后续）</span>
                  </div>
                ) : (
                  <div className="flex items-center justify-between gap-2 text-[11px] tabular-nums text-fg-muted">
                    <span className="truncate">{runtime?.message || '正在生成内容'}</span>
                    <span className="shrink-0 font-medium text-accent">
                      生成中 {progress > 0 && `${progress}%`}
                    </span>
                  </div>
                ))}
            </div>
          )}

          {status === 'failed' && !isBusy && (
            <NodeErrorBanner
              message={runtime?.message || data.output?.error || '生成失败'}
              canRetry={canMutateNode}
              onRetry={() => void handleRunGenerate()}
              className="nodrag mt-2 flex items-center justify-between gap-2 border-t border-danger/25 pt-1.5 pr-4 text-[11px] text-danger"
              retryClassName="inline-flex shrink-0 items-center gap-1 font-medium hover:underline cursor-pointer"
            />
          )}

          {/* Inside Bottom-Right Right-Angle Resize Grip */}
          {canEditActiveCanvas && !(isLocked || lockedByAgent) && (
            <div
              onPointerDown={handleResizePointerDown}
              title="拖动调整卡片尺寸"
              className={`lumen-node-hover-ui nodrag nopan absolute right-1 bottom-1 z-30 flex h-5 w-5 cursor-nwse-resize items-end justify-end p-0.5 ${
                isSingleSelected || isResizing
                  ? 'pointer-events-auto'
                  : 'pointer-events-none group-hover:pointer-events-auto'
              }`}
            >
              <svg
                width="14"
                height="14"
                viewBox="0 0 16 16"
                fill="none"
                stroke="currentColor"
                strokeWidth="1.75"
                strokeLinecap="round"
                strokeLinejoin="round"
                className={`text-fg-faint transition-opacity duration-150 hover:text-fg ${
                  isSingleSelected || isResizing
                    ? 'opacity-100'
                    : 'opacity-0 group-hover:opacity-100'
                }`}
                aria-hidden="true"
              >
                <path d="M14 6v8H6" />
              </svg>
            </div>
          )}
        </div>
      </div>

      {/* Bottom Parameter Console (conditionally mounted with explicit isVisible) */}
      {bottomComposerPresence.mounted && !dragging && (
        <NodeToolbar
          isVisible
          position={Position.Bottom}
          align="center"
          offset={14}
          style={{ zIndex: 1020 }}
          className="lumen-node-hover-ui nodrag nopan nowheel"
        >
        <div
          ref={bottomToolbarRef}
          style={
            toolbarLayout.offsetX !== 0 ||
            toolbarLayout.offsetY !== 0 ||
            toolbarLayout.isCompactZoom
              ? {
                  transform: `translate3d(${toolbarLayout.offsetX}px, ${toolbarLayout.offsetY}px, 0)${
                    toolbarLayout.isCompactZoom ? ' scale(0.88)' : ''
                  }`,
                  transformOrigin: 'top center',
                }
              : undefined
          }
          onPointerDown={(e) => e.stopPropagation()}
          onClick={(e) => e.stopPropagation()}
          className={`flex w-[min(520px,calc(var(--lumen-stage-w,100vw)-88px))] flex-col justify-between rounded-[12px] border border-line-strong bg-elevated ${
            toolbarLayout.isCompactZoom ? 'p-2.5' : 'p-3'
          } shadow-lm-lg transition-[opacity,translate] ${
            bottomComposerPresence.active
              ? 'translate-y-0 opacity-100 duration-180'
              : 'pointer-events-none -translate-y-1.5 opacity-0 duration-120'
          }`}
        >
          <div>
            <NodeUpstreamRefStrip
              upstreamRefs={upstreamRefs}
              allowVideoThumb
              emptyTextFallback="已连接的画布上下文节点"
              onAddRefClick={() => {
                setModelMenuOpen(false);
                setThinkingMenuOpen(false);
                startRefPickSession({
                  targetNodeId: id,
                  targetTitle: data.title || 'Text',
                  allowedModalities: ALLOWED_TEXT_REF_MODALITIES,
                  initialSelectedIds: upstreamRefs
                    .filter((u) => ALLOWED_TEXT_REF_MODALITIES.includes(u.modality))
                    .map((u) => u.nodeId),
                });
              }}
              addButtonTitle="在画布中多选文本/图片/视频/音频节点作为输入参考"
              countLabel={upstreamRefs.length > 0 ? `参考 ${upstreamRefs.length} 项` : null}
            />

            <div className="relative mb-2">
              <textarea
                ref={promptInputRef}
                value={localPrompt}
                onChange={handlePromptChange}
                onClick={handlePromptClick}
                onKeyUp={handlePromptKeyUp}
                onFocus={() => setLocalEditingNodeId(id)}
                onBlur={() => {
                  if (useRuntimeStore.getState().localEditingNodeId === id) {
                    setLocalEditingNodeId(null);
                  }
                  promptDirtyRef.current = false;
                  if (localPrompt !== (data.prompt ?? '')) {
                    void updateNodeData(id, { prompt: localPrompt });
                  }
                }}
                onKeyDown={(e) => {
                  if (handleMentionKeyDown(e)) return;
                  if (e.key === 'Enter' && !e.shiftKey && !e.nativeEvent.isComposing && e.keyCode !== 229) {
                    e.preventDefault();
                    void handleRunGenerate();
                  }
                }}
                rows={toolbarLayout.isCompactZoom ? 2 : 3}
                placeholder="输入画面或内容描述，输入 @ 引用角色或节点"
                className="w-full resize-none bg-transparent text-[13px] leading-relaxed text-fg placeholder:text-fg-faint outline-none"
              />

              {atMatch && mentionCandidates.length > 0 && (
                <div data-lumen-popover="at-ref" className="absolute bottom-full left-0 z-50 mb-1.5">
                  <AtMentionMenu
                    candidates={mentionCandidates}
                    query={atMatch.query}
                    activeIndex={atActiveIdx}
                    onHoverIndex={setAtActiveIdx}
                    onSelect={insertMentionCandidate}
                    onDismiss={() => setAtMatch(null)}
                  />
                </div>
              )}
            </div>
          </div>

          <div className="flex flex-wrap items-center justify-between gap-2 pt-1">
            <div className="flex flex-wrap items-center gap-1.5">
              <div data-lumen-popover="model" className="relative">
                <button
                  type="button"
                  onClick={() => {
                    setModelMenuOpen((v) => !v);
                    setThinkingMenuOpen(false);
                  }}
                  className={`inline-flex h-[26px] items-center gap-1.5 rounded-[6px] border px-2.5 text-[12px] font-medium transition-colors cursor-pointer ${
                    modelMenuOpen
                      ? 'border-accent/40 bg-accent-soft text-accent'
                      : 'border-line bg-control text-fg-muted hover:border-line-strong hover:text-fg'
                  }`}
                >
                  <ModelAccentIcon accent={activeModelMeta.accent} />
                  <span>{activeModelMeta.label}</span>
                  <ChevronDown className="h-3 w-3 opacity-70" strokeWidth={1.75} />
                </button>

                {modelMenuOpen && (
                  <div className={`${menuPopDirectionCls} nodrag nopan absolute left-0 z-50 max-h-[340px] w-[284px] overflow-y-auto overscroll-contain rounded-[12px] border border-line-strong bg-elevated p-1.5 shadow-lm-lg`}>
                    {TEXT_MODELS.map((m) => {
                      const isSel = m.id === selectedModel;
                      const switchBlockReason = isSel
                        ? null
                        : getTextModelSwitchBlockReason(m.id, textMediaRefs, providerStatus);
                      const isProviderReady =
                        !providerStatus.loaded ||
                        isNodeModelProviderConfigured('text', m.id, providerStatus);
                      const missingHint = !isProviderReady
                        ? getMissingProviderHintForNodeModel('text', m.id)
                        : '';
                      return (
                        <button
                          key={m.id}
                          type="button"
                          disabled={Boolean(switchBlockReason)}
                          aria-disabled={
                            !switchBlockReason && !isProviderReady ? true : undefined
                          }
                          title={switchBlockReason || missingHint || undefined}
                          onClick={() => handleSelectModel(m.id)}
                          className={`flex w-full items-center justify-between gap-2 rounded-[8px] px-2.5 py-2 text-left transition-colors ${
                            switchBlockReason
                              ? 'opacity-45 cursor-not-allowed'
                              : !isProviderReady
                                ? 'opacity-50 hover:bg-hover/60 cursor-pointer'
                                : isSel
                                  ? 'bg-control cursor-pointer'
                                  : 'hover:bg-hover cursor-pointer'
                          }`}
                        >
                          <div className="min-w-0 flex-1">
                            <div className="flex items-center gap-2 text-[13px] font-medium text-fg">
                              <ModelAccentIcon accent={m.accent} />
                              <span className="truncate">{m.label}</span>
                            </div>
                            <div className="mt-1 flex flex-wrap items-center gap-1">
                              {m.tags.map((tag) => (
                                <span
                                  key={tag}
                                  className="rounded-[5px] border border-line bg-panel px-1.5 py-0.5 text-[11px] text-fg-faint"
                                >
                                  {tag}
                                </span>
                              ))}
                            </div>
                            {switchBlockReason ? (
                              <div className="mt-1 text-[11px] text-fg-faint">
                                {switchBlockReason}
                              </div>
                            ) : (
                              missingHint && (
                                <div className="mt-1 text-[11px] text-warn">{missingHint}</div>
                              )
                            )}
                          </div>
                          {isSel && (
                            <Check className="h-3.5 w-3.5 shrink-0 text-accent" strokeWidth={2} />
                          )}
                        </button>
                      );
                    })}
                  </div>
                )}
              </div>

              <div data-lumen-popover="thinking" className="relative">
                <button
                  type="button"
                  onClick={() => {
                    setThinkingMenuOpen((v) => !v);
                    setModelMenuOpen(false);
                  }}
                  title="切换思考强度"
                  className={`inline-flex h-[26px] items-center gap-1.5 rounded-[6px] border px-2.5 text-[12px] font-medium transition-colors cursor-pointer ${
                    thinkingMenuOpen
                      ? 'border-accent/40 bg-accent-soft text-accent'
                      : 'border-line bg-control text-fg-muted hover:border-line-strong hover:text-fg'
                  }`}
                >
                  <Gauge
                    className={`h-3.5 w-3.5 shrink-0 ${
                      thinkingEffort === 'off'
                        ? 'text-fg-faint'
                        : thinkingEffort === 'expert'
                          ? 'text-accent'
                          : 'text-mod-text'
                    }`}
                    strokeWidth={1.75}
                  />
                  <span>思考 · {activeThinkingMeta.label}</span>
                </button>

                {thinkingMenuOpen && (
                  <div className={`${menuPopDirectionCls} absolute left-0 z-50 w-[168px] rounded-[12px] border border-line-strong bg-elevated p-1.5 shadow-lm-lg`}>
                    {TEXT_THINKING_OPTIONS.map((opt) => {
                      const isSel = opt.id === thinkingEffort;
                      return (
                        <button
                          key={opt.id}
                          type="button"
                          title={opt.desc}
                          onClick={() => handleSelectThinking(opt.id)}
                          className={`flex w-full items-center justify-between rounded-[8px] px-2.5 py-1.5 text-left text-[12px] transition-colors cursor-pointer ${
                            isSel
                              ? 'bg-control font-medium text-fg'
                              : 'text-fg-muted hover:bg-hover hover:text-fg'
                          }`}
                        >
                          <span className="flex items-center gap-2">
                            {opt.id === 'off' ? (
                              <TimerOff className="h-3.5 w-3.5 text-fg-faint" strokeWidth={1.75} />
                            ) : (
                              <Timer className="h-3.5 w-3.5 text-fg-muted" strokeWidth={1.75} />
                            )}
                            <span>{opt.label}</span>
                          </span>
                          {isSel && (
                            <Check className="h-3.5 w-3.5 shrink-0 text-accent" strokeWidth={2} />
                          )}
                        </button>
                      );
                    })}
                  </div>
                )}
              </div>
            </div>

            <NodeComposerVoiceSendControls
              dictating={dictating}
              onToggleDictation={toggleDictation}
              isBusy={isBusy}
              hasPrompt={Boolean(localPrompt.trim())}
              sendTitle="发送生成 (Enter)"
              onSend={() => void handleRunGenerate()}
              polishing={polishing}
              onPolish={() => {
                const raw = localPrompt.trim();
                if (!raw || isBusy || polishing || !canMutateNode) return;
                const curStatus = useRuntimeStore.getState().providerStatus;
                if (
                  curStatus.loaded &&
                  !isNodeModelProviderConfigured('text', selectedModel, curStatus)
                ) {
                  showToast(getMissingProviderHintForNodeModel('text', selectedModel), 'info');
                  openSettingsModal(true, 'providers');
                  return;
                }
                setPolishing(true);
                void polishNodePromptApi(
                  id,
                  raw,
                  'text',
                  {
                    thinking_effort: thinkingEffort,
                  },
                  { model: selectedModel },
                )
                  .then((res) => {
                    if (res.polished_prompt?.trim()) {
                      const polished = res.polished_prompt.trim();
                      setPrePolishPrompt(raw);
                      promptDirtyRef.current = false;
                      localPromptRef.current = polished;
                      setLocalPrompt(polished);
                      void updateNodeData(id, { prompt: polished });
                      showToast('已完成提示词专业润色，可点击「撤回」恢复原文', 'success');
                      requestAnimationFrame(() => promptInputRef.current?.focus());
                    }
                  })
                  .catch((err) => {
                    showToast(err instanceof Error ? err.message : '提示词润色失败', 'warning');
                  })
                  .finally(() => {
                    setPolishing(false);
                  });
              }}
              canUndoPolish={prePolishPrompt !== null && localPrompt !== prePolishPrompt}
              onUndoPolish={() => {
                if (prePolishPrompt === null) return;
                promptDirtyRef.current = false;
                localPromptRef.current = prePolishPrompt;
                setLocalPrompt(prePolishPrompt);
                void updateNodeData(id, { prompt: prePolishPrompt });
                setPrePolishPrompt(null);
                requestAnimationFrame(() => promptInputRef.current?.focus());
              }}
            />
          </div>
        </div>
      </NodeToolbar>
      )}

      {ctxMenuPortal}
    </div>
  );
}

export const TextMediaNode = memo(TextMediaNodeComponent);
