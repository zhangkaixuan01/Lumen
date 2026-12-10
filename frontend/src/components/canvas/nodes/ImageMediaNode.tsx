import { type DragEvent, memo, useEffect, useRef, useState } from 'react';
import { NodeToolbar, Position, useStore, type NodeProps } from '@xyflow/react';
import {
  Aperture,
  Camera,
  Check,
  ChevronDown,
  Crop,
  Grid,
  Image as ImageIcon,
  Layers,
  Maximize2,
  RefreshCw,
  Scissors,
  Sparkles,
  Sun,
  Upload,
  UserRound,
  Wand2,
  Zap,
} from 'lucide-react';
import {
  executeNodeDirect,
  polishNodePromptApi,
  saveNodeToAssetsApi,
  uploadAssetFile,
} from '@/api';
import {
  NodeRefPickOverlay,
  useNodeRefPickState,
} from '@/components/canvas/nodes/NodeRefPickOverlay';
import {
  NodeBranchMenus,
  NodeFlowHandles,
  NodeSideBranchButtons,
  NodeWireDragOverlay,
} from '@/components/canvas/nodes/shared/NodeBranchingHandles';
import { NodeHeaderBar, NodeLowDetailHeader } from '@/components/canvas/nodes/shared/NodeHeaderBar';
import {
  MiniRatioFrame,
  NodePinColorMenu,
  TopBarIconBtn,
} from '@/components/canvas/nodes/shared/NodePinColorMenu';
import {
  NodeCardWaitingOverlay,
  useNodeApprovalState,
} from '@/components/canvas/nodes/shared/NodeStatusBadges';
import {
  NodeComposerVoiceSendControls,
  NodeContextMenuPortal,
  NodeEmptyUploadPill,
  NodeToolbarCommonActions,
} from '@/components/canvas/nodes/shared/NodeToolbarCommonActions';
import { NodeUpstreamRefStrip } from '@/components/canvas/nodes/shared/NodeUpstreamRefStrip';
import {
  DEFAULT_RIGHT_GENERATE_ITEMS,
  fitNaturalMediaDims,
  IMAGE_LEFT_CONTEXT_ITEMS,
  isLowDetailSelector,
  resolveNodePinColors,
  TEXT_IMAGE_LEFT_CONTEXT_ITEMS,
  useIsSingleSelected,
  useNodeSpeechDictation,
  useUpstreamNodeRefs,
} from '@/components/canvas/nodes/shared/nodeConstants';
import { useNodeMention } from '@/components/canvas/nodes/shared/useNodeMention';
import { AtMentionMenu } from '@/components/common/AtMentionMenu';
import {
  getImageRatioSpec,
  IMAGE_MODELS,
  IMAGE_RATIO_SPECS,
  IMAGE_RESOLUTIONS,
  resolveCanonicalNodeModel,
  type ImageModelMeta,
  type ImageRatio,
  type ImageResolution,
} from '@/config/models';
import { useEscapeLayer } from '@/hooks/useEscapeLayer';
import { usePresence } from '@/hooks/usePresence';
import { useI18n } from '@/lib/i18n';
import { LAYERS } from '@/lib/layers';
import { validateMediaUploadFile } from '@/lib/mediaTools';
import { useCanvasStore } from '@/store/useCanvasStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import type { LumenMediaNode, PinColor } from '@/types/canvas';

export type { ImageRatio, ImageResolution };

const ALLOWED_REF_MODALITIES = TEXT_IMAGE_LEFT_CONTEXT_ITEMS.map((it) => it.modality);

function ImageModelAccentIcon({ accent }: { accent: ImageModelMeta['accent'] }) {
  if (accent === 'fast') {
    return <Zap className="h-3.5 w-3.5 shrink-0 text-warn" strokeWidth={1.75} />;
  }
  if (accent === 'studio') {
    return <Sparkles className="h-3.5 w-3.5 shrink-0 text-mod-image" strokeWidth={1.75} />;
  }
  return <Aperture className="h-3.5 w-3.5 shrink-0 text-accent" strokeWidth={1.75} />;
}

function isEligibleImageDrag(dt: DataTransfer): boolean {
  if (!dt.types.includes('Files')) return false;
  const item = dt.items?.[0];
  if (!item || !item.type) return true;
  return item.type.toLowerCase().startsWith('image/');
}

function ImageMediaNodeComponent({ id, data, selected, dragging }: NodeProps<LumenMediaNode>) {
  const isLowDetail = useStore(isLowDetailSelector);
  const isSingleSelected = useIsSingleSelected(selected);

  const [leftBranchOpen, setLeftBranchOpen] = useState(false);
  const [rightBranchOpen, setRightBranchOpen] = useState(false);
  const hasImageMedia = Boolean(data.output?.thumbnail_url || data.output?.url);
  const refPick = useNodeRefPickState(id, 'image', hasImageMedia);
  const canEditActiveCanvas = useCanvasStore((s) => s.canEditActiveCanvas);
  const toolbarPresence = usePresence(
    hasImageMedia &&
      isSingleSelected &&
      !leftBranchOpen &&
      !rightBranchOpen &&
      !refPick.active,
    160,
  );

  const { runtime, status, progress, isWaitingApproval, isBusy, lockedByAgent } =
    useNodeApprovalState(id, hasImageMedia);
  const isHighlighted = useRuntimeStore((s) => s.highlightedNodeId === id);
  const isFlashing = useRuntimeStore((s) => Boolean(s.flashingNodeIds[id]));
  const setNodeRuntime = useRuntimeStore((s) => s.setNodeRuntime);
  const openFullscreenNode = useRuntimeStore((s) => s.openFullscreenNode);
  const openImageStudio = useRuntimeStore((s) => s.openImageStudio);
  const openCharacterModal = useRuntimeStore((s) => s.openCharacterModal);
  const setLocalEditingNodeId = useRuntimeStore((s) => s.setLocalEditingNodeId);
  const showToast = useRuntimeStore((s) => s.showToast);
  const setComposerBanner = useRuntimeStore((s) => s.setComposerBanner);
  const startRefPickSession = useRuntimeStore((s) => s.startRefPickSession);

  const updateNodeData = useCanvasStore((s) => s.updateNodeData);
  const persistNodeSize = useCanvasStore((s) => s.persistNodeSize);
  const branchDownstreamNode = useCanvasStore((s) => s.branchDownstreamNode);

  const { t } = useI18n();

  // Composer state
  const [localPrompt, setLocalPrompt] = useState(data.prompt ?? '');
  const [polishing, setPolishing] = useState(false);
  const [prePolishPrompt, setPrePolishPrompt] = useState<string | null>(null);

  useEffect(() => {
    return () => {
      if (useRuntimeStore.getState().localEditingNodeId === id) {
        useRuntimeStore.getState().setLocalEditingNodeId(null);
      }
    };
  }, [id]);

  const [selectedModel, setSelectedModel] = useState(() =>
    resolveCanonicalNodeModel('image', data.model),
  );
  const [ratio, setRatio] = useState<ImageRatio>(
    getImageRatioSpec(data.params?.ratio ?? data.output?.ratio).ratio,
  );
  const [naturalSize, setNaturalSize] = useState<{ w: number; h: number } | null>(
    data.cardWidth && data.cardHeight && hasImageMedia
      ? { w: data.cardWidth, h: data.cardHeight }
      : null,
  );
  const [resolution, setResolution] = useState<ImageResolution>(
    data.params?.size === '4K' || data.params?.resolution === '4K'
      ? '4K'
      : data.params?.size === '1K' || data.params?.resolution === '1K'
        ? '1K'
        : '2K',
  );

  // Popovers & menus
  const [modelMenuOpen, setModelMenuOpen] = useState(false);
  const [ratioMenuOpen, setRatioMenuOpen] = useState(false);
  const [pinMenuOpen, setPinMenuOpen] = useState(false);
  const [versionMenuOpen, setVersionMenuOpen] = useState(false);
  const [ctxMenuPos, setCtxMenuPos] = useState<{ x: number; y: number } | null>(null);
  const [savedFlag, setSavedFlag] = useState(false);
  const [isDragOver, setIsDragOver] = useState(false);

  const nodeRootRef = useRef<HTMLDivElement | null>(null);
  const ctxMenuRef = useRef<HTMLDivElement | null>(null);
  const promptInputRef = useRef<HTMLTextAreaElement | null>(null);
  const fileUploadInputRef = useRef<HTMLInputElement | null>(null);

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
    setLocalPrompt,
    promptInputRef,
    allowedModalities: ALLOWED_REF_MODALITIES,
  });

  const { dictating, toggleDictation, stopDictation } = useNodeSpeechDictation({
    getCurrentPrompt: () => localPrompt,
    onTranscript: setLocalPrompt,
    focusElement: () => promptInputRef.current?.focus(),
  });

  useEffect(() => {
    if (document.activeElement !== promptInputRef.current) {
      setLocalPrompt(data.prompt ?? '');
    }
  }, [data.prompt]);

  useEffect(() => {
    setSelectedModel(resolveCanonicalNodeModel('image', data.model));
  }, [data.model]);

  useEffect(() => {
    setRatio(getImageRatioSpec(data.params?.ratio ?? data.output?.ratio).ratio);
    setResolution(
      data.params?.size === '4K' || data.params?.resolution === '4K'
        ? '4K'
        : data.params?.size === '1K' || data.params?.resolution === '1K'
          ? '1K'
          : '2K',
    );
  }, [data.params, data.output?.ratio]);

  useEffect(() => {
    if (!isSingleSelected || data.locked || lockedByAgent) {
      setModelMenuOpen(false);
      setRatioMenuOpen(false);
      setAtMatch(null);
      setPinMenuOpen(false);
    }
  }, [isSingleSelected, data.locked, lockedByAgent, setAtMatch]);

  const anyMenuOpen =
    modelMenuOpen ||
    ratioMenuOpen ||
    Boolean(atMatch && mentionCandidates.length > 0) ||
    pinMenuOpen ||
    versionMenuOpen ||
    leftBranchOpen ||
    rightBranchOpen ||
    Boolean(ctxMenuPos);

  useEscapeLayer(
    anyMenuOpen,
    () => {
      setModelMenuOpen(false);
      setRatioMenuOpen(false);
      setAtMatch(null);
      setPinMenuOpen(false);
      setVersionMenuOpen(false);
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
      const insideKey = popEl?.getAttribute('data-lumen-popover') ?? null;
      const popNode = popEl?.getAttribute('data-lumen-popover-node');
      const sameNodeBranch = !popNode || popNode === id;
      if (insideKey !== 'model') setModelMenuOpen(false);
      if (insideKey !== 'ratio') setRatioMenuOpen(false);
      if (insideKey !== 'at-ref') setAtMatch(null);
      if (insideKey !== 'pin') setPinMenuOpen(false);
      if (insideKey !== 'version') setVersionMenuOpen(false);
      if (insideKey !== 'left-branch' || !sameNodeBranch) setLeftBranchOpen(false);
      if (insideKey !== 'right-branch' || !sameNodeBranch) setRightBranchOpen(false);
      setCtxMenuPos(null);
    };
    window.addEventListener('pointerdown', onDown, true);
    return () => {
      window.removeEventListener('pointerdown', onDown, true);
    };
  }, [anyMenuOpen, id, setAtMatch]);

  const pinColors = resolveNodePinColors(data);
  const versions = data.output?.versions ?? [];
  const activeVersion = data.output?.active_version ?? versions.length;
  const activeVerItem =
    versions.find((v) => v.version === activeVersion) ?? versions[versions.length - 1];
  const imageSrc = data.output?.thumbnail_url || data.output?.url || '';
  const hasContent = Boolean(imageSrc);
  const isUploadedImage =
    hasContent &&
    (Boolean(data.params?.is_uploaded) ||
      Boolean(
        activeVerItem?.prompt &&
          /^(本地上传|拖入上传|粘贴上传|上传素材):/.test(activeVerItem.prompt),
      ));
  const canMutateNode = canEditActiveCanvas && !data.locked && !lockedByAgent;
  const bottomComposerPresence = usePresence(
    canEditActiveCanvas &&
      !data.locked &&
      !lockedByAgent &&
      isSingleSelected &&
      !leftBranchOpen &&
      !rightBranchOpen &&
      !isUploadedImage &&
      !refPick.active,
    160,
  );

  const activeRatioSpec = getImageRatioSpec(ratio);
  const displayCardSize =
    hasContent && naturalSize
      ? naturalSize
      : { w: activeRatioSpec.cardW, h: activeRatioSpec.cardH };
  const activeModelMeta =
    IMAGE_MODELS.find((m) => m.id === selectedModel) ?? IMAGE_MODELS[0];

  const upstreamRefs = useUpstreamNodeRefs(id, isSingleSelected);
  const refImageCount = upstreamRefs.filter((r) => r.modality === 'image').length;

  const handleSelectRatio = (nextRatio: ImageRatio) => {
    setRatio(nextRatio);
    setNaturalSize(null);
    const spec = getImageRatioSpec(nextRatio);
    updateNodeData(id, {
      params: { ...(data.params ?? {}), ratio: nextRatio, size: resolution, resolution },
    });
    persistNodeSize(id, spec.cardW, spec.cardH);
  };

  const handleSelectResolution = (nextRes: ImageResolution) => {
    setResolution(nextRes);
    updateNodeData(id, {
      params: { ...(data.params ?? {}), ratio, size: nextRes, resolution: nextRes },
    });
  };

  const handleSelectModel = (modelId: string) => {
    setSelectedModel(modelId);
    setModelMenuOpen(false);
    updateNodeData(id, { model: modelId });
  };

  const handleTogglePinColor = (c: Exclude<PinColor, null>) => {
    const next = pinColors.includes(c)
      ? pinColors.filter((x) => x !== c)
      : [...pinColors, c];
    updateNodeData(id, { pinColors: next });
  };

  const handleUploadImageFile = async (file: File | undefined) => {
    if (!file || !canEditActiveCanvas || data.locked || lockedByAgent || isBusy) return;
    const check = validateMediaUploadFile(file);
    if (!check.ok || check.modality !== 'image') {
      setComposerBanner({ kind: 'error', text: check.error || '请上传常见图片格式 (PNG/JPG/WEBP)' });
      return;
    }
    try {
      setNodeRuntime(id, { status: 'generating', progress: 40, message: '上传图片中...' });
      const uploaded = await uploadAssetFile(file);
      const nextVer = versions.length + 1;
      const newVerItem = {
        version: nextVer,
        prompt: `本地上传: ${file.name}`,
        created_at: new Date().toISOString(),
        url: uploaded.url,
        thumbnail_url: uploaded.thumbnail_url,
        ratio,
      };
      updateNodeData(id, {
        title:
          data.title && data.title !== 'Image' && data.title !== '图像'
            ? data.title
            : file.name.slice(0, 32),
        params: {
          ...(data.params ?? {}),
          is_uploaded: true,
        },
        output: {
          ...data.output,
          url: uploaded.url,
          thumbnail_url: uploaded.thumbnail_url,
          ratio,
          active_version: nextVer,
          versions: [...versions, newVerItem],
        },
      });
      setNodeRuntime(id, { status: 'done', progress: 100, message: '' });
    } catch (err) {
      setNodeRuntime(id, {
        status: 'failed',
        progress: 0,
        message: err instanceof Error ? err.message : '上传失败',
      });
    }
  };

  const handleDropFileOnNode = async (e: DragEvent<HTMLDivElement>) => {
    setIsDragOver(false);
    if (!canEditActiveCanvas || data.locked || lockedByAgent || isBusy) return;
    const file = e.dataTransfer.files?.[0];
    if (!file) return;
    const check = validateMediaUploadFile(file);
    if (check.modality !== 'image') return;
    e.preventDefault();
    e.stopPropagation();
    await handleUploadImageFile(file);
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

  const handleDownload = () => {
    setCtxMenuPos(null);
    if (!imageSrc) return;
    const a = document.createElement('a');
    a.href = data.output?.url || imageSrc;
    a.download = `${data.title || 'image'}_v${activeVersion || 1}`;
    a.click();
  };

  const handleSpawnAiImageAction = (label: string, extraParams?: Record<string, unknown>) => {
    setCtxMenuPos(null);
    const rawBase = (localPrompt.trim() || (data.prompt ?? '').trim());
    const isBareFilenameOrUpload =
      isUploadedImage ||
      Boolean(data.params?.is_uploaded) ||
      !rawBase ||
      /^(本地上传|拖入上传|粘贴上传|上传素材)\s*[:：]/i.test(rawBase) ||
      /^[^\s]+\.(png|jpe?g|webp|gif|bmp|svg|tiff?|avif)$/i.test(rawBase);

    let prompt: string;
    if (label === '4K 超清细节增强') {
      const cleanEnhancePrompt =
        '保持原图主体、构图、人物五官与光影色彩完全一致，进行 4K 超清细节增强与质感修复';
      prompt = isBareFilenameOrUpload
        ? cleanEnhancePrompt
        : `${rawBase} · ${cleanEnhancePrompt}`;
    } else if (isBareFilenameOrUpload) {
      prompt =
        label === '向外扩图延展'
          ? '保持原图主体、构图与光影色彩自然衔接，向外扩图延展画面边界'
          : label === '智能抠图去背景'
            ? '精准提取画面核心主体并去除背景，输出干净的透明底图像'
            : label;
    } else {
      prompt = `${rawBase} · [${label}]`;
    }

    const newId = branchDownstreamNode(id, 'image');
    if (!newId) return;
    const cleanSourceTitle =
      (data.title || '图片').replace(/\.(png|jpe?g|webp|gif|bmp|svg|tiff?|avif)$/i, '').trim() ||
      '图片';
    const nextParams = {
      ratio,
      size: resolution,
      resolution,
      is_uploaded: false,
      ...(data.output?.url ? { reference_images: [data.output.url] } : {}),
      ...(extraParams ?? {}),
    };
    setNodeRuntime(newId, { status: 'generating', progress: 20, message: `${label}中...` });
    void Promise.resolve(
      updateNodeData(newId, {
        title: `${cleanSourceTitle} · ${label}`,
        prompt,
        model: selectedModel,
        params: nextParams,
      }),
    )
      .then(() => executeNodeDirect(newId, prompt, selectedModel, nextParams))
      .catch((err) => {
        const msg = err instanceof Error ? err.message : '生成失败';
        setNodeRuntime(newId, { status: 'failed', progress: 0, message: msg });
        setComposerBanner({ kind: 'error', text: msg });
      });
  };

  const handleRunGenerate = async () => {
    if (!canEditActiveCanvas || data.locked || lockedByAgent) return;
    if (dictating) stopDictation({ discardPending: true });
    const promptToRun = localPrompt.trim() || (data.prompt ?? '').trim();
    if (!promptToRun || isBusy) return;
    const cleanParams: Record<string, unknown> = {
      ratio,
      size: resolution,
      resolution,
      is_uploaded: false,
    };
    setNodeRuntime(id, {
      status: 'generating',
      progress: 15,
      message: t.canvas.directGenerating,
    });
    try {
      await updateNodeData(id, {
        executionMode: 'manual',
        prompt: promptToRun,
        model: selectedModel,
        params: cleanParams,
      });
      await executeNodeDirect(id, promptToRun, selectedModel, cleanParams);
    } catch (err) {
      const msg = err instanceof Error ? err.message : '生成失败';
      setNodeRuntime(id, {
        status: 'failed',
        progress: 0,
        message: msg,
      });
      setComposerBanner({ kind: 'error', text: msg });
    }
  };

  const handlePolishPrompt = async () => {
    const raw = localPrompt.trim() || (data.prompt ?? '').trim();
    if (!raw || isBusy || polishing || !canMutateNode) return;
    setPolishing(true);
    try {
      const res = await polishNodePromptApi(id, raw, 'image', { ratio, resolution });
      if (res.polished_prompt?.trim()) {
        const polished = res.polished_prompt.trim();
        setPrePolishPrompt(raw);
        setLocalPrompt(polished);
        void updateNodeData(id, { prompt: polished });
        showToast('已扩写润色提示词，可点击「撤回」恢复原文', 'success');
        requestAnimationFrame(() => promptInputRef.current?.focus());
      }
    } catch (err) {
      showToast(err instanceof Error ? err.message : '提示词润色失败', 'warning');
    } finally {
      setPolishing(false);
    }
  };

  const handleUndoPolish = () => {
    if (prePolishPrompt === null) return;
    setLocalPrompt(prePolishPrompt);
    void updateNodeData(id, { prompt: prePolishPrompt });
    setPrePolishPrompt(null);
    requestAnimationFrame(() => promptInputRef.current?.focus());
  };

  const isTransparentBg = Boolean(data.params?.transparent_bg);
  const checkerboardCls = isTransparentBg
    ? 'bg-[linear-gradient(45deg,var(--lm-bg-control)_25%,transparent_25%),linear-gradient(-45deg,var(--lm-bg-control)_25%,transparent_25%),linear-gradient(45deg,transparent_75%,var(--lm-bg-control)_75%),linear-gradient(-45deg,transparent_75%,var(--lm-bg-control)_75%)] bg-[length:16px_16px] bg-[position:0_0,0_8px,8px_-8px,-8px_0]'
    : '';

  const ctxMenuPortal = (
    <NodeContextMenuPortal
      nodeId={id}
      ctxMenuRef={ctxMenuRef}
      ctxMenuPos={ctxMenuPos}
      onClose={() => setCtxMenuPos(null)}
      hasContent={hasContent}
      locked={data.locked}
      lockedByAgent={lockedByAgent}
      onSaveAsset={() => void handleSaveAsset()}
      maxBottomReserve={hasContent ? 540 : 240}
      customContentActions={
        canEditActiveCanvas ? (
          <>
            <button
              type="button"
              onClick={() => {
                setCtxMenuPos(null);
                openCharacterModal(true, id);
              }}
              className="flex w-full items-center gap-2.5 rounded-[8px] px-3 py-2 text-left font-medium transition-colors duration-100 hover:bg-control cursor-pointer"
            >
              <UserRound className="h-4 w-4 shrink-0 text-fg-muted" strokeWidth={1.75} />
              <span>存为角色资产卡</span>
            </button>
            <button
              type="button"
              onClick={() => {
                setCtxMenuPos(null);
                openImageStudio(id, 'cutout');
              }}
              className="flex w-full items-center gap-2.5 rounded-[8px] px-3 py-2 text-left font-medium transition-colors duration-100 hover:bg-control cursor-pointer"
            >
              <Layers className="h-4 w-4 shrink-0 text-fg-muted" strokeWidth={1.75} />
              <span>抠图与图层拆解</span>
            </button>
            <button
              type="button"
              onClick={() => {
                setCtxMenuPos(null);
                openImageStudio(id, 'split');
              }}
              className="flex w-full items-center gap-2.5 rounded-[8px] px-3 py-2 text-left font-medium transition-colors duration-100 hover:bg-control cursor-pointer"
            >
              <Grid className="h-4 w-4 shrink-0 text-fg-muted" strokeWidth={1.75} />
              <span>快速切分宫格</span>
            </button>
            <button
              type="button"
              onClick={() => handleSpawnAiImageAction('向外扩图延展', { ratio: '16:9' })}
              className="flex w-full items-center gap-2.5 rounded-[8px] px-3 py-2 text-left font-medium transition-colors duration-100 hover:bg-control cursor-pointer"
            >
              <Crop className="h-4 w-4 shrink-0 text-fg-muted" strokeWidth={1.75} />
              <span>扩图 (Outpaint)</span>
            </button>
            <button
              type="button"
              onClick={() => handleSpawnAiImageAction('智能抠图去背景', { transparent_bg: true })}
              className="flex w-full items-center gap-2.5 rounded-[8px] px-3 py-2 text-left font-medium transition-colors duration-100 hover:bg-control cursor-pointer"
            >
              <Scissors className="h-4 w-4 shrink-0 text-fg-muted" strokeWidth={1.75} />
              <span>抠图去背景</span>
            </button>
            <button
              type="button"
              onClick={() =>
                handleSpawnAiImageAction('4K 超清细节增强', {
                  size: '4K',
                  resolution: '4K',
                })
              }
              className="flex w-full items-center gap-2.5 rounded-[8px] px-3 py-2 text-left font-medium transition-colors duration-100 hover:bg-control cursor-pointer"
            >
              <Sparkles className="h-4 w-4 shrink-0 text-fg-muted" strokeWidth={1.75} />
              <span>超清增强</span>
            </button>
            <button
              type="button"
              disabled={lockedByAgent}
              onClick={() => {
                setCtxMenuPos(null);
                openImageStudio(id, 'resize');
              }}
              className="flex w-full items-center gap-2.5 rounded-[8px] px-3 py-2 text-left font-medium transition-colors duration-100 hover:bg-control disabled:opacity-40 cursor-pointer"
            >
              <Maximize2 className="h-4 w-4 shrink-0 text-fg-muted" strokeWidth={1.75} />
              <span>调整像素尺寸</span>
            </button>
          </>
        ) : undefined
      }
    />
  );

  // Low-zoom LOD card
  if (
    isLowDetail &&
    !toolbarPresence.mounted &&
    !bottomComposerPresence.mounted &&
    !leftBranchOpen &&
    !rightBranchOpen
  ) {
    return (
      <div
        ref={nodeRootRef}
        style={{ width: displayCardSize.w, height: displayCardSize.h }}
        onContextMenu={(e) => {
          e.preventDefault();
          e.stopPropagation();
          if (refPick.active) return;
          setCtxMenuPos({ x: e.clientX, y: e.clientY });
        }}
        className={`lumen-node-card relative flex flex-col items-center justify-center rounded-[12px] border border-line bg-panel shadow-lm-sm ${checkerboardCls} ${
          refPick.isIneligible ? 'opacity-30 grayscale-[35%]' : ''
        }`}
      >
        <NodeFlowHandles />
        <NodeRefPickOverlay state={refPick} />
        <NodeLowDetailHeader
          Icon={ImageIcon}
          modality="image"
          title={data.title}
          defaultTitle="Image"
        />
        {hasContent ? (
          <img
            src={imageSrc}
            alt={data.title || 'Image'}
            draggable={false}
            className={`h-full w-full rounded-[11px] select-none ${
              isTransparentBg ? 'object-contain' : 'object-cover'
            }`}
          />
        ) : (
          <ImageIcon className="h-7 w-7 text-mod-image/65" strokeWidth={1.75} />
        )}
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
      <input
        ref={fileUploadInputRef}
        type="file"
        accept="image/*"
        className="hidden"
        onChange={(e) => {
          const f = e.target.files?.[0];
          e.target.value = '';
          void handleUploadImageFile(f);
        }}
      />

      {/* Top Action Bar (only when image content exists) */}
      <NodeToolbar
        isVisible={toolbarPresence.mounted && !dragging}
        position={Position.Top}
        align="center"
        offset={34}
        style={{ zIndex: 1020 }}
        className="lumen-node-hover-ui nodrag nopan"
      >
        <div
          onPointerDown={(e) => e.stopPropagation()}
          onClick={(e) => e.stopPropagation()}
          className={`flex origin-bottom items-center gap-0.5 rounded-[10px] border border-line-strong bg-elevated/95 p-1 shadow-lm-md backdrop-blur-md transition-[opacity,translate,scale] ${
            toolbarPresence.active
              ? 'translate-y-0 scale-100 opacity-100 duration-180'
              : 'pointer-events-none translate-y-1 scale-[0.98] opacity-0 duration-120'
          }`}
        >
          {canEditActiveCanvas && (
            <>
              {!lockedByAgent && (
                <>
                  <TopBarIconBtn label="裁剪" onClick={() => openImageStudio(id, 'crop')}>
                    <Crop className="h-3.5 w-3.5" strokeWidth={1.75} />
                  </TopBarIconBtn>
                  <TopBarIconBtn label="局部重绘" onClick={() => openImageStudio(id, 'inpaint')}>
                    <Wand2 className="h-3.5 w-3.5" strokeWidth={1.75} />
                  </TopBarIconBtn>
                  <TopBarIconBtn label="打光" onClick={() => openImageStudio(id, 'relight')}>
                    <Sun className="h-3.5 w-3.5" strokeWidth={1.75} />
                  </TopBarIconBtn>
                </>
              )}
              <TopBarIconBtn
                label="透明抠图"
                onClick={() => handleSpawnAiImageAction('智能抠图去背景', { transparent_bg: true })}
              >
                <Scissors className="h-3.5 w-3.5" strokeWidth={1.75} />
              </TopBarIconBtn>
              <TopBarIconBtn label="图层拆解" onClick={() => openImageStudio(id, 'cutout')}>
                <Layers className="h-3.5 w-3.5" strokeWidth={1.75} />
              </TopBarIconBtn>
              <TopBarIconBtn label="宫格切分" onClick={() => openImageStudio(id, 'split')}>
                <Grid className="h-3.5 w-3.5" strokeWidth={1.75} />
              </TopBarIconBtn>
              <TopBarIconBtn label="多角度" onClick={() => openImageStudio(id, 'angle')}>
                <Camera className="h-3.5 w-3.5" strokeWidth={1.75} />
              </TopBarIconBtn>
              {canMutateNode && !isBusy && (
                <TopBarIconBtn
                  label="替换图片"
                  onClick={() => fileUploadInputRef.current?.click()}
                >
                  <Upload className="h-3.5 w-3.5" strokeWidth={1.75} />
                </TopBarIconBtn>
              )}

              <span className="mx-0.5 h-4 w-px bg-line" />

              {!lockedByAgent && (
                <>
                  <NodePinColorMenu
                    pinColors={pinColors}
                    pinMenuOpen={pinMenuOpen}
                    onToggleMenu={() => setPinMenuOpen((v) => !v)}
                    onToggleColor={handleTogglePinColor}
                    onClearColors={() => {
                      updateNodeData(id, { pinColors: [] });
                      setPinMenuOpen(false);
                    }}
                  />

                  <span className="mx-0.5 h-4 w-px bg-line" />
                </>
              )}
            </>
          )}

          <NodeToolbarCommonActions
            savedFlag={savedFlag}
            onSaveAsset={() => void handleSaveAsset()}
            onDownload={handleDownload}
            downloadLabel="下载原图"
            onFullscreen={() => openFullscreenNode(id, false)}
            fullscreenLabel="全屏查看"
          />
        </div>
      </NodeToolbar>

      {/* External Header Row Above Card */}
      <NodeHeaderBar
        nodeId={id}
        title={data.title}
        defaultTitle="Image"
        Icon={ImageIcon}
        modality="image"
        isSingleSelected={isSingleSelected}
        pinColors={pinColors}
        locked={data.locked}
        lockedByAgent={lockedByAgent}
        agentName={data.agentName}
        agentColor={data.agentColor}
        isWaitingApproval={isWaitingApproval}
        isBusy={isBusy}
        progress={progress}
        status={status}
        versions={versions}
        activeVersion={activeVersion}
        versionMenuOpen={versionMenuOpen}
        setVersionMenuOpen={setVersionMenuOpen}
        versionMenuWidthClass="w-44"
        onContextMenu={(e) => {
          e.preventDefault();
          e.stopPropagation();
          if (refPick.active) return;
          setCtxMenuPos({ x: e.clientX, y: e.clientY });
        }}
        renderVersionContent={(v) => (
          <>
            {(v.thumbnail_url || v.url) && (
              <img
                src={v.thumbnail_url || v.url}
                alt={`v${v.version}`}
                className="h-5 w-5 shrink-0 rounded-[4px] object-cover"
              />
            )}
            <span className="truncate">v{v.version}</span>
          </>
        )}
      />

      {/* Left & Right Branching Menus */}
      <NodeBranchMenus
        nodeId={id}
        leftBranchOpen={leftBranchOpen}
        setLeftBranchOpen={setLeftBranchOpen}
        rightBranchOpen={rightBranchOpen}
        setRightBranchOpen={setRightBranchOpen}
        leftItems={IMAGE_LEFT_CONTEXT_ITEMS}
        rightItems={DEFAULT_RIGHT_GENERATE_ITEMS}
        hideLeftBranch={isUploadedImage}
      />

      {/* Main Image Card */}
      <div className="relative">
        <NodeSideBranchButtons
          nodeId={id}
          selected={selected}
          isSingleSelected={isSingleSelected}
          leftBranchOpen={leftBranchOpen}
          setLeftBranchOpen={setLeftBranchOpen}
          rightBranchOpen={rightBranchOpen}
          setRightBranchOpen={setRightBranchOpen}
          hideLeftBranch={
            isUploadedImage || Boolean(data.locked) || lockedByAgent || status === 'generating'
          }
        />

        <div
          style={{ width: displayCardSize.w, height: displayCardSize.h }}
          onContextMenu={(e) => {
            e.preventDefault();
            e.stopPropagation();
            if (refPick.active) return;
            setCtxMenuPos({ x: e.clientX, y: e.clientY });
          }}
          onDragOver={(e) => {
            if (
              canEditActiveCanvas &&
              !data.locked &&
              !lockedByAgent &&
              !isBusy &&
              isEligibleImageDrag(e.dataTransfer)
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
            if (hasContent) {
              openFullscreenNode(id, false);
            } else if (canEditActiveCanvas && !data.locked && !lockedByAgent && !isBusy) {
              fileUploadInputRef.current?.click();
            }
          }}
          className={`lumen-node-card relative flex items-center justify-center overflow-hidden rounded-[12px] border border-line bg-panel shadow-lm-sm transition-[width,height,border-color,opacity] duration-180 group-hover:border-line-strong ${checkerboardCls} ${
            isBusy ? 'lumen-gen-shimmer' : ''
          } ${isHighlighted ? '!border-accent' : ''} ${
            isDragOver && canEditActiveCanvas && !data.locked && !lockedByAgent && !isBusy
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
              className="lumen-brand-bar pointer-events-none absolute top-0 left-0 z-20 h-[2px] transition-[width] duration-300"
            />
          )}
          <NodeRefPickOverlay state={refPick} />
          <NodeWireDragOverlay nodeId={id} />
          {isWaitingApproval && <NodeCardWaitingOverlay hasContent={hasContent} />}

          {hasContent ? (
            <>
              <img
                src={imageSrc}
                alt={data.title || 'Image'}
                loading="lazy"
                decoding="async"
                draggable={false}
                onLoad={(e) => {
                  const nw = e.currentTarget.naturalWidth;
                  const nh = e.currentTarget.naturalHeight;
                  if (nw > 0 && nh > 0) {
                    const fitted = fitNaturalMediaDims(nw, nh, { w: 256, h: 256 });
                    if (
                      !naturalSize ||
                      Math.abs(naturalSize.w - fitted.w) > 2 ||
                      Math.abs(naturalSize.h - fitted.h) > 2
                    ) {
                      setNaturalSize(fitted);
                      if (
                        !data.cardWidth ||
                        !data.cardHeight ||
                        Math.abs(data.cardWidth - fitted.w) > 2 ||
                        Math.abs(data.cardHeight - fitted.h) > 2
                      ) {
                        persistNodeSize(id, fitted.w, fitted.h, { recordHistory: false });
                      }
                    }
                  }
                }}
                className={`h-full w-full select-none ${
                  isTransparentBg ? 'object-contain' : 'object-cover'
                }`}
              />
              {canEditActiveCanvas && !data.locked && !lockedByAgent && !isBusy && (
                <button
                  type="button"
                  onPointerDown={(e) => e.stopPropagation()}
                  onClick={(e) => {
                    e.stopPropagation();
                    fileUploadInputRef.current?.click();
                  }}
                  className="lumen-node-hover-ui nodrag pointer-events-none absolute top-2 right-2 z-20 inline-flex items-center gap-1 rounded-[6px] border border-white/15 bg-black/65 px-2 py-1 text-[11px] font-medium text-white opacity-0 backdrop-blur-sm transition-opacity duration-150 group-hover:pointer-events-auto group-hover:opacity-100 hover:bg-black/80 cursor-pointer"
                >
                  <Upload className="h-3 w-3" strokeWidth={1.75} />
                  <span>替换</span>
                </button>
              )}
            </>
          ) : (
            <div className="flex flex-col items-center justify-center gap-2 px-4 text-center select-none">
              <div className="flex h-9 w-9 items-center justify-center rounded-[10px] border border-line bg-control/60 text-mod-image">
                <ImageIcon className="h-4 w-4" strokeWidth={1.75} />
              </div>
              <span className="text-[12px] text-fg-faint">
                {canEditActiveCanvas ? '拖入或点击上传图片' : '暂无图片内容'}
              </span>
              {canEditActiveCanvas && !data.locked && !lockedByAgent && !isBusy && (
                <div
                  onPointerDown={(e) => e.stopPropagation()}
                  onClick={(e) => e.stopPropagation()}
                  className="nodrag mt-0.5"
                >
                  <NodeEmptyUploadPill onUploadClick={() => fileUploadInputRef.current?.click()} />
                </div>
              )}
            </div>
          )}

          {isBusy && (
            <div className="pointer-events-none absolute bottom-2 left-2 z-20 inline-flex items-center gap-1.5 rounded-[6px] border border-line-strong bg-elevated/90 px-2 py-0.5 text-[11px] font-medium tabular-nums text-fg shadow-lm-sm backdrop-blur-sm">
              <span className="h-1.5 w-1.5 shrink-0 rounded-full bg-accent animate-pulse" />
              <span>生成中 {Math.max(8, progress)}%</span>
            </div>
          )}

          {status === 'failed' && !isBusy && (
            <div className="nodrag absolute inset-x-2 bottom-2 z-20 flex items-center justify-between gap-2 rounded-[8px] border border-danger/30 bg-elevated/95 px-2.5 py-1.5 text-[11px] text-danger shadow-lm-sm backdrop-blur-sm">
              <span className="truncate">{runtime?.message || data.output?.error || '生成失败'}</span>
              {canMutateNode && (
                <button
                  type="button"
                  onClick={(e) => {
                    e.stopPropagation();
                    void handleRunGenerate();
                  }}
                  className="inline-flex shrink-0 items-center gap-1 font-medium text-fg hover:text-accent cursor-pointer"
                >
                  <RefreshCw className="h-3 w-3" strokeWidth={1.75} />
                  <span>重试</span>
                </button>
              )}
            </div>
          )}
        </div>
      </div>

      {/* Bottom Parameter Console */}
      <NodeToolbar
        isVisible={bottomComposerPresence.mounted && !dragging}
        position={Position.Bottom}
        align="center"
        offset={14}
        style={{ zIndex: 1020 }}
        className="lumen-node-hover-ui nodrag nopan nowheel"
      >
        <div
          onPointerDown={(e) => e.stopPropagation()}
          onClick={(e) => e.stopPropagation()}
          className={`flex w-[min(520px,calc(var(--lumen-stage-w,100vw)-88px))] flex-col justify-between rounded-[12px] border border-line-strong bg-elevated p-3 text-fg shadow-lm-lg transition-[opacity,translate] ${
            bottomComposerPresence.active
              ? 'translate-y-0 opacity-100 duration-180'
              : 'pointer-events-none -translate-y-1.5 opacity-0 duration-120'
          }`}
        >
          <div>
            <NodeUpstreamRefStrip
              upstreamRefs={upstreamRefs}
              onAddRefClick={() => {
                setModelMenuOpen(false);
                setRatioMenuOpen(false);
                startRefPickSession({
                  targetNodeId: id,
                  targetTitle: data.title || 'Image',
                  allowedModalities: ALLOWED_REF_MODALITIES,
                  initialSelectedIds: upstreamRefs
                    .filter((u) => ALLOWED_REF_MODALITIES.includes(u.modality))
                    .map((u) => u.nodeId),
                });
              }}
              addButtonTitle="在画布中多选文本/图片节点作为参考"
              countLabel={refImageCount > 0 ? `参考图 ${refImageCount} 张` : null}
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
                  if (localPrompt !== (data.prompt ?? '')) {
                    void updateNodeData(id, { prompt: localPrompt });
                  }
                }}
                onKeyDown={(e) => {
                  if (handleMentionKeyDown(e)) return;
                  if (e.key === 'Enter' && !e.shiftKey && !e.nativeEvent.isComposing) {
                    e.preventDefault();
                    void handleRunGenerate();
                  }
                }}
                rows={3}
                placeholder="输入画面描述，输入 @ 引用角色或节点"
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
                    setRatioMenuOpen(false);
                  }}
                  className={`inline-flex h-[26px] items-center gap-1.5 rounded-[6px] border px-2.5 text-[12px] font-medium transition-colors cursor-pointer ${
                    modelMenuOpen
                      ? 'border-accent/40 bg-accent-soft text-accent'
                      : 'border-line bg-control text-fg-muted hover:border-line-strong hover:text-fg'
                  }`}
                >
                  <ImageModelAccentIcon accent={activeModelMeta.accent} />
                  <span>{activeModelMeta.label}</span>
                  <ChevronDown className="h-3 w-3 opacity-70" strokeWidth={1.75} />
                </button>

                {modelMenuOpen && (
                  <div className="lumen-anim-popover-up-left absolute bottom-full left-0 z-50 mb-1.5 w-[276px] max-w-[calc(var(--lumen-stage-w,100vw)-112px)] rounded-[12px] border border-line-strong bg-elevated p-1.5 shadow-lm-lg">
                    {IMAGE_MODELS.map((m) => {
                      const isSel = m.id === selectedModel;
                      return (
                        <button
                          key={m.id}
                          type="button"
                          onClick={() => handleSelectModel(m.id)}
                          className={`flex w-full items-center justify-between gap-2 rounded-[8px] px-2.5 py-2 text-left transition-colors cursor-pointer ${
                            isSel ? 'bg-control' : 'hover:bg-hover'
                          }`}
                        >
                          <div className="min-w-0 flex-1">
                            <div className="flex items-center gap-2 text-[13px] font-medium text-fg">
                              <ImageModelAccentIcon accent={m.accent} />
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

              <div data-lumen-popover="ratio" className="relative">
                <button
                  type="button"
                  onClick={() => {
                    setRatioMenuOpen((v) => !v);
                    setModelMenuOpen(false);
                  }}
                  title="选择分辨率与画面比例"
                  className={`inline-flex h-[26px] items-center gap-1.5 rounded-[6px] border px-2.5 text-[12px] font-medium tabular-nums transition-colors cursor-pointer ${
                    ratioMenuOpen
                      ? 'border-accent/40 bg-accent-soft text-accent'
                      : 'border-line bg-control text-fg-muted hover:border-line-strong hover:text-fg'
                  }`}
                >
                  <MiniRatioFrame
                    iconW={Math.max(8, Math.round(activeRatioSpec.iconW * 0.85))}
                    iconH={Math.max(8, Math.round(activeRatioSpec.iconH * 0.85))}
                    active={ratioMenuOpen}
                  />
                  <span>
                    {ratio} · {resolution}
                  </span>
                  <ChevronDown className="h-3 w-3 opacity-70" strokeWidth={1.75} />
                </button>

                {ratioMenuOpen && (
                  <div className="lumen-anim-popover-up-left absolute bottom-full left-0 z-50 mb-1.5 w-[316px] max-w-[calc(var(--lumen-stage-w,100vw)-112px)] rounded-[12px] border border-line-strong bg-elevated p-3 shadow-lm-lg">
                    <div className="mb-1.5 text-[11px] font-medium text-fg-faint">分辨率</div>
                    <div className="mb-3 grid grid-cols-3 gap-1 rounded-[8px] border border-line bg-control p-0.5">
                      {IMAGE_RESOLUTIONS.map((resOpt) => {
                        const isAct = resolution === resOpt;
                        return (
                          <button
                            key={resOpt}
                            type="button"
                            onClick={() => handleSelectResolution(resOpt)}
                            className={`rounded-[6px] py-1 text-[12px] font-medium tabular-nums transition-colors cursor-pointer ${
                              isAct
                                ? 'bg-elevated text-fg shadow-lm-sm'
                                : 'text-fg-muted hover:text-fg'
                            }`}
                          >
                            {resOpt}
                          </button>
                        );
                      })}
                    </div>

                    <div className="mb-1.5 text-[11px] font-medium text-fg-faint">比例</div>
                    <div className="grid grid-cols-5 gap-1">
                      {IMAGE_RATIO_SPECS.map((sp) => {
                        const isAct = ratio === sp.ratio;
                        return (
                          <button
                            key={sp.ratio}
                            type="button"
                            onClick={() => handleSelectRatio(sp.ratio)}
                            className={`flex flex-col items-center justify-center gap-1 rounded-[8px] border py-2 transition-colors cursor-pointer ${
                              isAct
                                ? 'border-accent/40 bg-accent-soft text-accent'
                                : 'border-transparent text-fg-muted hover:bg-control hover:text-fg'
                            }`}
                          >
                            <MiniRatioFrame iconW={sp.iconW} iconH={sp.iconH} active={isAct} />
                            <span
                              className={`text-[11px] tabular-nums ${
                                isAct ? 'font-semibold' : 'font-normal'
                              }`}
                            >
                              {sp.ratio}
                            </span>
                          </button>
                        );
                      })}
                    </div>
                  </div>
                )}
              </div>
            </div>

            <NodeComposerVoiceSendControls
              dictating={dictating}
              onToggleDictation={toggleDictation}
              isBusy={isBusy}
              hasPrompt={Boolean(localPrompt.trim() || (data.prompt ?? '').trim())}
              sendTitle="生成图片 (Enter)"
              onSend={() => void handleRunGenerate()}
              polishing={polishing}
              onPolish={() => void handlePolishPrompt()}
              canUndoPolish={prePolishPrompt !== null && localPrompt !== prePolishPrompt}
              onUndoPolish={handleUndoPolish}
            />
          </div>
        </div>
      </NodeToolbar>

      {ctxMenuPortal}
    </div>
  );
}

export const ImageMediaNode = memo(ImageMediaNodeComponent);
