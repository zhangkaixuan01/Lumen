import { type DragEvent, memo, useEffect, useMemo, useRef, useState } from 'react';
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
  Scissors,
  Sparkles,
  Sun,
  Upload,
  UserRound,
  Wand2,
  X,
  Zap,
} from 'lucide-react';
import {
  executeNodeDirect,
  polishNodePromptApi,
  saveNodeToAssetsApi,
  uploadAssetFile,
} from '@/api';
import { buildUploadedNodeOutput, downloadMediaFile } from '@/api/library';
import {
  NodeRefPickOverlay,
  useNodeRefPickState,
} from '@/components/canvas/nodes/NodeRefPickOverlay';
import { NodeErrorBanner } from '@/components/canvas/nodes/shared/NodeErrorBanner';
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
import { useToolbarViewportLayout } from '@/components/canvas/nodes/shared/useClampedToolbarOffset';
import { useNodeMention } from '@/components/canvas/nodes/shared/useNodeMention';
import { AtMentionMenu } from '@/components/common/AtMentionMenu';
import {
  clampImageResolutionForModel,
  getImageModelCapabilities,
  getImageRatioSpec,
  getMissingProviderHintForNodeModel,
  IMAGE_MODELS,
  IMAGE_RATIO_SPECS,
  isNodeModelProviderConfigured,
  resolveCanonicalNodeModel,
  type ImageModelMeta,
  type ImageRatio,
  type ImageResolution,
} from '@/config/models';
import { getImageModelSwitchBlockReason } from '@/lib/connectionValidator';
import { resolveActiveCanvasUploadSpace } from '@/lib/canvasUpload';
import { useEscapeLayer } from '@/hooks/useEscapeLayer';
import { usePresence } from '@/hooks/usePresence';
import { useI18n } from '@/lib/i18n';
import { LAYERS } from '@/lib/layers';
import { extractMediaUrlStrings, inferImageMimeFromUrl } from '@/lib/mediaParams';
import { validateMediaUploadFile } from '@/lib/mediaTools';
import { useCanvasStore } from '@/store/useCanvasStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import type { LumenMediaNode, NodeModality, PinColor } from '@/types/canvas';

export type { ImageRatio, ImageResolution };

const SEEDREAM_55_MODEL_ID = 'volcengine:doubao-seedream-5-5-261028';
const WAN_27_IMAGE_PRO_MODEL_ID = 'dashscope:wan2.7-image-pro';
const ARK_SEEDREAM55_EXCLUSIVE_HINT = '需配置火山方舟 API Key（Seedream 5.5 专属能力）';
const IMAGE_INDEX_BADGE_MODALITIES: readonly NodeModality[] = ['image'];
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

function collectParamImageUrls(params?: Record<string, unknown> | null): string[] {
  if (!params) return [];
  const seen = new Set<string>();
  const out: string[] = [];
  for (const raw of [params.reference_images, params.reference_image_url, params.image_url]) {
    for (const s of extractMediaUrlStrings(raw)) {
      if (!seen.has(s)) {
        seen.add(s);
        out.push(s);
      }
    }
  }
  return out;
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
  const providerStatus = useRuntimeStore((s) => s.providerStatus);
  const openSettingsModal = useRuntimeStore((s) => s.openSettingsModal);
  const isArkSeedream55Blocked = providerStatus.loaded && !providerStatus.arkEnabled;

  const updateNodeData = useCanvasStore((s) => s.updateNodeData);
  const persistNodeSize = useCanvasStore((s) => s.persistNodeSize);
  const branchDownstreamNode = useCanvasStore((s) => s.branchDownstreamNode);

  const { t } = useI18n();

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
  const [resolution, setResolution] = useState<ImageResolution>(() =>
    clampImageResolutionForModel(
      data.params?.size ?? data.params?.resolution,
      resolveCanonicalNodeModel('image', data.model),
      '2K',
    ),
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
    setLocalPrompt: setUserPrompt,
    promptInputRef,
    allowedModalities: ALLOWED_REF_MODALITIES,
  });

  const { dictating, toggleDictation, stopDictation } = useNodeSpeechDictation({
    getCurrentPrompt: () => localPromptRef.current,
    onTranscript: setUserPrompt,
    focusElement: () => promptInputRef.current?.focus(),
  });

  useEffect(() => {
    if (document.activeElement !== promptInputRef.current) {
      const serverPrompt = data.prompt ?? '';
      promptDirtyRef.current = false;
      localPromptRef.current = serverPrompt;
      setLocalPrompt(serverPrompt);
    }
  }, [data.prompt]);

  useEffect(() => {
    setSelectedModel(resolveCanonicalNodeModel('image', data.model));
  }, [data.model]);

  useEffect(() => {
    const nextModel = resolveCanonicalNodeModel('image', data.model);
    setRatio(getImageRatioSpec(data.params?.ratio ?? data.output?.ratio).ratio);
    setResolution(
      clampImageResolutionForModel(data.params?.size ?? data.params?.resolution, nextModel, '2K'),
    );
  }, [data.params, data.output?.ratio, data.model]);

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
      const branchBtnEl = target.closest?.('[data-lumen-branch-btn]') as HTMLElement | null;
      const branchSide = branchBtnEl?.getAttribute('data-lumen-branch-btn');
      const insideKey =
        popEl?.getAttribute('data-lumen-popover') ??
        (branchSide ? `${branchSide}-branch` : null);
      const popNode =
        popEl?.getAttribute('data-lumen-popover-node') ??
        branchBtnEl?.getAttribute('data-lumen-branch-node');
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
  const rawOutputMeta = data.output as Record<string, unknown> | undefined;
  const versionsCount =
    typeof rawOutputMeta?.versions_count === 'number' ? rawOutputMeta.versions_count : undefined;
  const versionsTrimmed = Boolean(rawOutputMeta?.versions_trimmed);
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
  const canEditImageDictation =
    canEditActiveCanvas &&
    !data.locked &&
    !lockedByAgent &&
    isSingleSelected &&
    !leftBranchOpen &&
    !rightBranchOpen &&
    !isUploadedImage &&
    !refPick.active;
  const bottomComposerPresence = usePresence(canEditImageDictation, 160);
  const bottomToolbarRef = useRef<HTMLDivElement | null>(null);
  const toolbarLayout = useToolbarViewportLayout(
    bottomComposerPresence.mounted && !dragging,
    bottomToolbarRef,
  );
  const menuPopDirectionCls =
    toolbarLayout.nearTopViewport && !toolbarLayout.nearBottomViewport
      ? 'lumen-anim-popover-tl top-full mt-1.5'
      : 'lumen-anim-popover-up-left bottom-full mb-1.5';

  const plannedPromptText = (localPrompt || data.prompt || '').trim();
  const rawImageDataRec = data as unknown as Record<string, unknown>;
  const rawImageCfgRec =
    rawImageDataRec.config && typeof rawImageDataRec.config === 'object'
      ? (rawImageDataRec.config as Record<string, unknown>)
      : null;
  const imageSkipReason = String(
    runtime?.lastSkipReason ??
      rawImageCfgRec?.last_skip_reason ??
      rawImageDataRec.last_skip_reason ??
      data.params?.last_skip_reason ??
      '',
  ).trim();
  const imageSkipReasonTip =
    imageSkipReason === 'cancelled'
      ? '该节点上次生成已手动放弃，随时可点击重新生成'
      : imageSkipReason === 'skipped'
        ? '该节点在确认卡片中已跳过，随时可点击生成'
        : imageSkipReason || undefined;
  const isImageExplicitSkipped =
    Boolean(imageSkipReason) ||
    (runtime?.status as string) === 'skipped' ||
    Boolean(runtime?.message && runtime.message.includes('跳过'));
  const isPlannedOrSkippedEmptyImage =
    !hasContent &&
    !isBusy &&
    Boolean(plannedPromptText) &&
    (isImageExplicitSkipped ||
      data.executionMode !== 'manual' ||
      Boolean(data.agentName) ||
      Boolean(data.params?.planned_by_agent));

  useEffect(() => {
    if (!canEditImageDictation || isLowDetail) {
      stopDictation({ discardPending: true });
    }
  }, [canEditImageDictation, isLowDetail, stopDictation]);

  const activeRatioSpec = getImageRatioSpec(ratio);
  const displayCardSize =
    hasContent && naturalSize
      ? naturalSize
      : { w: activeRatioSpec.cardW, h: activeRatioSpec.cardH };
  const activeModelMeta =
    IMAGE_MODELS.find((m) => m.id === selectedModel) ?? IMAGE_MODELS[0];
  const modelCaps = getImageModelCapabilities(selectedModel);
  const availableResolutions = modelCaps.resolutions;

  const upstreamRefs = useUpstreamNodeRefs(id, isSingleSelected);
  const refImageCount = upstreamRefs.filter((r) => r.modality === 'image').length;
  const isLayerDecomp = Boolean(data.params?.layer_decomposition);
  const isTransparentBg =
    Boolean(data.params?.transparent_bg) ||
    String(data.params?.background ?? '').trim().toLowerCase() === 'transparent';
  const explicitParamImageUrls = useMemo(() => collectParamImageUrls(data.params), [data.params]);
  const preservedAnnotatedRefUrl = useMemo(() => {
    const raw = data.params?.annotated_ref_url;
    const trimmed = typeof raw === 'string' ? raw.trim() : '';
    if (!trimmed) return null;
    const rawRefs = data.params?.reference_images;
    if (!Array.isArray(rawRefs)) return null;
    const inRefImages = rawRefs.some((item) => {
      if (typeof item === 'string') return item.trim() === trimmed;
      if (item && typeof item === 'object' && 'url' in item) {
        return String((item as Record<string, unknown>).url ?? '').trim() === trimmed;
      }
      return false;
    });
    return inRefImages ? trimmed : null;
  }, [data.params]);
  const effectiveExplicitImageUrls = useMemo(() => {
    if (!hasContent) return explicitParamImageUrls;
    return preservedAnnotatedRefUrl ? [preservedAnnotatedRefUrl] : undefined;
  }, [hasContent, explicitParamImageUrls, preservedAnnotatedRefUrl]);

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
    const safeRes = clampImageResolutionForModel(nextRes, selectedModel, '2K');
    setResolution(safeRes);
    updateNodeData(id, {
      params: { ...(data.params ?? {}), ratio, size: safeRes, resolution: safeRes },
    });
  };

  const resolveSingleImageSourceMime = () => {
    const effectiveRefImgCount = Math.max(refImageCount, explicitParamImageUrls.length);
    let sourceMimeType = String(
      data.params?.source_mime_type ?? data.params?.mime_type ?? '',
    ).trim();
    if (!sourceMimeType && effectiveRefImgCount === 1) {
      const singleUpstreamImg = upstreamRefs.find((r) => r.modality === 'image');
      if (singleUpstreamImg) {
        const srcNode = useCanvasStore
          .getState()
          .nodes.find(
            (n): n is LumenMediaNode =>
              n.id === singleUpstreamImg.nodeId && n.type === 'mediaNode',
          );
        sourceMimeType =
          String(srcNode?.data.output?.mime_type ?? '').trim() ||
          inferImageMimeFromUrl(singleUpstreamImg.url || singleUpstreamImg.thumb) ||
          '';
      }
      if (!sourceMimeType && explicitParamImageUrls.length === 1) {
        sourceMimeType = inferImageMimeFromUrl(explicitParamImageUrls[0]) ?? '';
      }
    }
    return { effectiveRefImgCount, sourceMimeType };
  };

  const handleSelectModel = (modelId: string) => {
    const clampedRes = clampImageResolutionForModel(resolution, modelId, '2K');
    const candidateParams: Record<string, unknown> = {
      ...(data.params ?? {}),
      ratio,
      size: clampedRes,
      resolution: clampedRes,
    };
    const { effectiveRefImgCount, sourceMimeType } = resolveSingleImageSourceMime();
    const hardBlockReason = getImageModelSwitchBlockReason(
      modelId,
      candidateParams,
      effectiveRefImgCount,
      {
        prompt: localPrompt || data.prompt || '',
        ...(sourceMimeType ? { sourceMimeType } : {}),
      },
    );
    if (hardBlockReason) {
      showToast(`无法切换模型：${hardBlockReason}`, 'warning');
      return;
    }

    const curStatus = useRuntimeStore.getState().providerStatus;
    if (curStatus.loaded && !isNodeModelProviderConfigured('image', modelId, curStatus)) {
      setModelMenuOpen(false);
      showToast(getMissingProviderHintForNodeModel('image', modelId), 'info');
      openSettingsModal(true, 'providers');
      return;
    }
    setModelMenuOpen(false);

    setSelectedModel(modelId);
    const rawPrevSize = String(data.params?.size ?? '').trim();
    const rawPrevRes = String(data.params?.resolution ?? '').trim();
    const shouldPersistParams =
      clampedRes !== resolution || rawPrevSize !== clampedRes || rawPrevRes !== clampedRes;
    if (shouldPersistParams) {
      if (clampedRes !== resolution) setResolution(clampedRes);
      updateNodeData(id, {
        model: modelId,
        params: candidateParams,
      });
      if (
        clampedRes !== resolution ||
        (rawPrevSize !== '' && rawPrevSize.toUpperCase() !== clampedRes)
      ) {
        const targetMeta = IMAGE_MODELS.find((m) => m.id === modelId);
        showToast(
          `已切换至 ${targetMeta?.label ?? modelId}：分辨率已自动调整为 ${clampedRes}`,
          'info',
        );
      }
    } else {
      updateNodeData(id, { model: modelId });
    }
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
    const originCanvasId = useCanvasStore.getState().activeCanvasId;
    try {
      setNodeRuntime(id, { status: 'generating', progress: 40, message: '上传图片中...' });
      const uploaded = await uploadAssetFile(file, resolveActiveCanvasUploadSpace());
      if (originCanvasId && useCanvasStore.getState().activeCanvasId !== originCanvasId) return;
      const latestNode = useCanvasStore.getState().nodes.find((n) => n.id === id);
      const curOutput =
        latestNode && latestNode.type === 'mediaNode' ? latestNode.data.output : data.output;
      const curVersions = curOutput?.versions ?? versions;
      const prevCount = curOutput?.versions_count ?? 0;
      const maxVer = Math.max(
        curOutput?.versions_max_version ?? 0,
        prevCount,
        curOutput?.active_version ?? 0,
        ...curVersions.map((v) => v.version ?? 0),
        curVersions.length,
      );
      const nextVer = maxVer + 1;
      const hasPriorGeneratedVersions =
        prevCount > curVersions.length ||
        curVersions.some(
          (v) =>
            !(
              v.prompt &&
              /^(本地上传|拖入上传|粘贴上传|上传素材)\s*[:：]/.test(v.prompt)
            ),
        );
      const uploadedPatch = buildUploadedNodeOutput(uploaded, {
        file,
        mimeType: file.type || uploaded.mime_type || undefined,
        prompt: `本地上传: ${file.name}`,
      });
      const firstVer = uploadedPatch.versions[0];
      const resolvedRatio = uploadedPatch.ratio ?? ratio;
      const newVerItem = {
        ...firstVer,
        version: nextVer,
        ...(resolvedRatio ? { ratio: resolvedRatio } : {}),
      };
      const nextParams: Record<string, unknown> = {
        ...(data.params ?? {}),
        is_uploaded: true,
        source: 'upload',
      };
      if (uploadedPatch.ratio) {
        nextParams.ratio = uploadedPatch.ratio;
      }
      updateNodeData(id, {
        title:
          data.title && data.title !== 'Image' && data.title !== '图像'
            ? data.title
            : file.name.slice(0, 32),
        ...(!hasPriorGeneratedVersions ? { model: undefined } : {}),
        params: nextParams,
        output: {
          ...curOutput,
          ...uploadedPatch,
          ...(resolvedRatio ? { ratio: resolvedRatio } : {}),
          active_version: nextVer,
          active_version_id: null,
          versions: [...curVersions, newVerItem],
          versions_count: Math.max(prevCount, curVersions.length) + 1,
          versions_max_version: nextVer,
        } as LumenMediaNode['data']['output'],
      });
      setNodeRuntime(id, { status: 'done', progress: 100, message: '' });
    } catch (err) {
      if (originCanvasId && useCanvasStore.getState().activeCanvasId !== originCanvasId) return;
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
    const targetUrl = data.output?.url || imageSrc;
    if (!targetUrl) return;
    const mime = (data.output?.mime_type || '').toLowerCase();
    const ext = mime.includes('webp')
      ? 'webp'
      : mime.includes('jpeg') || mime.includes('jpg') || /\.jpe?g(\?|$)/i.test(targetUrl)
        ? 'jpg'
        : mime.includes('gif')
          ? 'gif'
          : 'png';
    const baseName = `${data.title || 'image'}_v${activeVersion || 1}`.replace(
      /[\\/:*?"<>|]+/g,
      '_',
    );
    const filename = baseName.toLowerCase().endsWith(`.${ext}`) ? baseName : `${baseName}.${ext}`;
    void downloadMediaFile(targetUrl, filename, {
      assetId: data.output?.asset_id,
      nodeId: id,
    }).catch((err) => {
      showToast(err instanceof Error ? err.message : '下载图片失败', 'warning');
    });
  };

  const resolveUpscale4kTargetModel = (): string => {
    const curStatus = useRuntimeStore.getState().providerStatus;
    const curCaps = getImageModelCapabilities(selectedModel);
    if (
      curCaps.resolutions.includes('4K') &&
      (!curStatus.loaded || isNodeModelProviderConfigured('image', selectedModel, curStatus))
    ) {
      return selectedModel;
    }
    if (!curStatus.loaded || curStatus.arkEnabled) {
      return SEEDREAM_55_MODEL_ID;
    }
    if (curStatus.dashscopeKeyEnabled) {
      return WAN_27_IMAGE_PRO_MODEL_ID;
    }
    return curCaps.resolutions.includes('4K') ? selectedModel : SEEDREAM_55_MODEL_ID;
  };

  const handleSpawnAiImageAction = (
    label: string,
    extraParams?: Record<string, unknown>,
    overrideModel?: string,
  ) => {
    setCtxMenuPos(null);
    const curStatus = useRuntimeStore.getState().providerStatus;
    let targetModel = overrideModel ?? selectedModel;
    if (
      !overrideModel &&
      curStatus.loaded &&
      !isNodeModelProviderConfigured('image', targetModel, curStatus) &&
      (isUploadedImage || !data.model)
    ) {
      if (curStatus.arkEnabled) {
        targetModel = SEEDREAM_55_MODEL_ID;
      } else if (curStatus.dashscopeKeyEnabled) {
        targetModel = WAN_27_IMAGE_PRO_MODEL_ID;
      }
    }
    if (curStatus.loaded && !isNodeModelProviderConfigured('image', targetModel, curStatus)) {
      const hint =
        overrideModel === SEEDREAM_55_MODEL_ID && !curStatus.arkEnabled
          ? ARK_SEEDREAM55_EXCLUSIVE_HINT
          : getMissingProviderHintForNodeModel('image', targetModel);
      showToast(hint, 'info');
      openSettingsModal(true, 'providers');
      return;
    }
    const rawBase = (localPrompt.trim() || (data.prompt ?? '').trim());
    const isBareFilenameOrUpload =
      isUploadedImage ||
      Boolean(data.params?.is_uploaded) ||
      !rawBase ||
      /^(本地上传|拖入上传|粘贴上传|上传素材)\s*[:：]/i.test(rawBase) ||
      /^[^\s]+\.(png|jpe?g|webp|gif|bmp|svg|tiff?|avif)$/i.test(rawBase);

    let prompt: string;
    let actionModeParams: Record<string, unknown> = {};
    if (label === '智能抠图去背景') {
      prompt = '精准提取画面核心主体并去除背景，输出干净的透明底 PNG 图像';
      actionModeParams = {
        studio_mode: 'cutout',
        cutout: true,
        transparent_bg: true,
      };
    } else if (label === '向外扩图延展') {
      prompt = '自然无缝向外延展画面环境与背景，保持透视、光影色温与画风材质浑然一体';
      actionModeParams = {
        studio_mode: 'outpaint',
        studio_action: 'outpaint',
      };
    } else if (label === '4K 超清细节增强') {
      const cleanEnhancePrompt =
        '保持原图主体、构图、人物五官与光影色彩完全一致，进行 4K 超清细节增强与质感修复';
      prompt = isBareFilenameOrUpload
        ? cleanEnhancePrompt
        : `${rawBase} · ${cleanEnhancePrompt}`;
    } else if (isBareFilenameOrUpload) {
      prompt = label;
    } else {
      prompt = `${rawBase} · [${label}]`;
    }

    const newId = branchDownstreamNode(id, 'image');
    if (!newId) return;
    const cleanSourceTitle =
      (data.title || '图片').replace(/\.(png|jpe?g|webp|gif|bmp|svg|tiff?|avif)$/i, '').trim() ||
      '图片';
    const effRes = clampImageResolutionForModel(
      extraParams?.size ?? extraParams?.resolution ?? resolution,
      targetModel,
      '2K',
    );
    const nextParams: Record<string, unknown> = {
      ratio,
      size: effRes,
      resolution: effRes,
      is_uploaded: false,
      ...(data.output?.url ? { reference_images: [data.output.url] } : {}),
      ...(extraParams ?? {}),
      ...actionModeParams,
    };
    if (label === '智能抠图去背景') {
      delete nextParams.background;
    }
    setNodeRuntime(newId, { status: 'generating', progress: 20, message: `${label}中...` });
    void Promise.resolve(
      updateNodeData(newId, {
        title: `${cleanSourceTitle} · ${label}`,
        prompt,
        model: targetModel,
        params: nextParams,
      }),
    )
      .then(() => executeNodeDirect(newId, prompt, targetModel, nextParams))
      .catch((err) => {
        const msg = err instanceof Error ? err.message : '生成失败';
        setNodeRuntime(newId, { status: 'failed', progress: 0, message: msg });
        setComposerBanner({ kind: 'error', text: msg });
      });
  };

  const handleRunGenerate = async () => {
    if (!canEditActiveCanvas || data.locked || lockedByAgent) return;
    stopDictation({ discardPending: true });
    const promptToRun = localPrompt.trim() || (data.prompt ?? '').trim();
    if ((!promptToRun && !isLayerDecomp) || isBusy) return;
    const curStatus = useRuntimeStore.getState().providerStatus;
    if (curStatus.loaded && !isNodeModelProviderConfigured('image', selectedModel, curStatus)) {
      showToast(getMissingProviderHintForNodeModel('image', selectedModel), 'info');
      openSettingsModal(true, 'providers');
      return;
    }
    const effectiveRes = clampImageResolutionForModel(resolution, selectedModel, '2K');
    const cleanParams: Record<string, unknown> = {
      ...(data.params ?? {}),
      ratio,
      size: effectiveRes,
      resolution: effectiveRes,
      is_uploaded: false,
    };
    if (hasContent) {
      if (preservedAnnotatedRefUrl) {
        cleanParams.reference_images = [preservedAnnotatedRefUrl];
      } else {
        delete cleanParams.reference_images;
        delete cleanParams.annotated_ref_url;
      }
      delete cleanParams.reference_image_url;
      delete cleanParams.image_url;
    }
    if (hasContent || !cleanParams.mask_url) {
      delete cleanParams.mask_url;
      delete cleanParams.mask_bbox_pct;
    }
    setNodeRuntime(id, {
      status: 'generating',
      progress: 15,
      message: t.canvas.directGenerating,
    });
    try {
      promptDirtyRef.current = false;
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
    const curStatus = useRuntimeStore.getState().providerStatus;
    if (curStatus.loaded && !isNodeModelProviderConfigured('image', selectedModel, curStatus)) {
      showToast(getMissingProviderHintForNodeModel('image', selectedModel), 'info');
      openSettingsModal(true, 'providers');
      return;
    }
    setPolishing(true);
    try {
      const res = await polishNodePromptApi(
        id,
        raw,
        'image',
        {
          model: selectedModel,
          ratio,
          size: resolution,
          resolution,
          ...(data.params?.transparent_bg !== undefined
            ? { transparent_bg: data.params.transparent_bg }
            : {}),
          ...(data.params?.layer_decomposition !== undefined
            ? { layer_decomposition: data.params.layer_decomposition }
            : {}),
        },
        { model: selectedModel },
      );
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
    } catch (err) {
      showToast(err instanceof Error ? err.message : '提示词润色失败', 'warning');
    } finally {
      setPolishing(false);
    }
  };

  const handleUndoPolish = () => {
    if (prePolishPrompt === null) return;
    promptDirtyRef.current = false;
    localPromptRef.current = prePolishPrompt;
    setLocalPrompt(prePolishPrompt);
    void updateNodeData(id, { prompt: prePolishPrompt });
    setPrePolishPrompt(null);
    requestAnimationFrame(() => promptInputRef.current?.focus());
  };

  const checkerboardCls = isTransparentBg
    ? 'bg-[linear-gradient(45deg,var(--lm-bg-control)_25%,transparent_25%),linear-gradient(-45deg,var(--lm-bg-control)_25%,transparent_25%),linear-gradient(45deg,transparent_75%,var(--lm-bg-control)_75%),linear-gradient(-45deg,transparent_75%,var(--lm-bg-control)_75%)] bg-[length:16px_16px] bg-[position:0_0,0_8px,8px_-8px,-8px_0]'
    : '';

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
              disabled={isArkSeedream55Blocked}
              title={isArkSeedream55Blocked ? ARK_SEEDREAM55_EXCLUSIVE_HINT : undefined}
              onClick={() => {
                setCtxMenuPos(null);
                openImageStudio(id, 'cutout');
              }}
              className="flex w-full items-center gap-2.5 rounded-[8px] px-3 py-2 text-left font-medium transition-colors duration-100 hover:bg-control disabled:opacity-40 disabled:cursor-not-allowed cursor-pointer"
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
              disabled={lockedByAgent}
              onClick={() => {
                setCtxMenuPos(null);
                openImageStudio(id, 'outpaint' as Parameters<typeof openImageStudio>[1]);
              }}
              className="flex w-full items-center gap-2.5 rounded-[8px] px-3 py-2 text-left font-medium transition-colors duration-100 hover:bg-control disabled:opacity-40 cursor-pointer"
            >
              <Maximize2 className="h-4 w-4 shrink-0 text-fg-muted" strokeWidth={1.75} />
              <span>扩图 (Outpaint)</span>
            </button>
            <button
              type="button"
              disabled={isArkSeedream55Blocked}
              title={isArkSeedream55Blocked ? ARK_SEEDREAM55_EXCLUSIVE_HINT : undefined}
              onClick={() =>
                handleSpawnAiImageAction(
                  '智能抠图去背景',
                  { transparent_bg: true },
                  SEEDREAM_55_MODEL_ID,
                )
              }
              className="flex w-full items-center gap-2.5 rounded-[8px] px-3 py-2 text-left font-medium transition-colors duration-100 hover:bg-control disabled:opacity-40 disabled:cursor-not-allowed cursor-pointer"
            >
              <Scissors className="h-4 w-4 shrink-0 text-fg-muted" strokeWidth={1.75} />
              <span>抠图去背景</span>
            </button>
            <button
              type="button"
              onClick={() =>
                handleSpawnAiImageAction(
                  '4K 超清细节增强',
                  {
                    size: '4K',
                    resolution: '4K',
                  },
                  resolveUpscale4kTargetModel(),
                )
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
  ) : null;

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
            loading="lazy"
            decoding="async"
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
                  <TopBarIconBtn
                    label="扩图 (Outpaint)"
                    onClick={() =>
                      openImageStudio(id, 'outpaint' as Parameters<typeof openImageStudio>[1])
                    }
                  >
                    <Maximize2 className="h-3.5 w-3.5" strokeWidth={1.75} />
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
                label={isArkSeedream55Blocked ? ARK_SEEDREAM55_EXCLUSIVE_HINT : '透明抠图'}
                onClick={() => {
                  if (isArkSeedream55Blocked) {
                    showToast(ARK_SEEDREAM55_EXCLUSIVE_HINT, 'info');
                    openSettingsModal(true, 'providers');
                    return;
                  }
                  handleSpawnAiImageAction(
                    '智能抠图去背景',
                    { transparent_bg: true },
                    SEEDREAM_55_MODEL_ID,
                  );
                }}
              >
                <Scissors
                  className={`h-3.5 w-3.5 ${isArkSeedream55Blocked ? 'opacity-40' : ''}`}
                  strokeWidth={1.75}
                />
              </TopBarIconBtn>
              <TopBarIconBtn
                label={isArkSeedream55Blocked ? ARK_SEEDREAM55_EXCLUSIVE_HINT : '图层拆解'}
                onClick={() => {
                  if (isArkSeedream55Blocked) {
                    showToast(ARK_SEEDREAM55_EXCLUSIVE_HINT, 'info');
                    openSettingsModal(true, 'providers');
                    return;
                  }
                  openImageStudio(id, 'cutout');
                }}
              >
                <Layers
                  className={`h-3.5 w-3.5 ${isArkSeedream55Blocked ? 'opacity-40' : ''}`}
                  strokeWidth={1.75}
                />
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
      )}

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
        gracefulLanding={runtime?.gracefulLanding}
        progress={progress}
        status={status}
        versions={versions}
        versionsCount={versionsCount}
        versionsTrimmed={versionsTrimmed}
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
            } else if (
              !isPlannedOrSkippedEmptyImage &&
              canEditActiveCanvas &&
              !data.locked &&
              !lockedByAgent &&
              !isBusy
            ) {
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
                  className="lumen-node-hover-ui nodrag pointer-events-none absolute top-2 right-2 z-20 inline-flex items-center gap-1 rounded-[6px] border border-white/15 bg-black/75 px-2 py-1 text-[11px] font-medium text-white opacity-0 transition-opacity duration-150 group-hover:pointer-events-auto group-hover:opacity-100 hover:bg-black/85 cursor-pointer"
                >
                  <Upload className="h-3 w-3" strokeWidth={1.75} />
                  <span>替换</span>
                </button>
              )}
            </>
          ) : isPlannedOrSkippedEmptyImage ? (
            <div className="flex h-full w-full flex-col items-center justify-center gap-2.5 px-4 py-3 text-center select-none">
              <span
                title={imageSkipReasonTip}
                className={`inline-flex items-center gap-1.5 rounded-full border px-2.5 py-0.5 text-[11px] font-medium ${
                  isImageExplicitSkipped
                    ? 'border-warn/35 bg-warn/12 text-amber-800 dark:text-warn'
                    : 'border-accent/35 bg-accent-soft text-accent'
                }`}
              >
                <span
                  className={`h-1.5 w-1.5 shrink-0 rounded-full ${
                    isImageExplicitSkipped ? 'bg-warn' : 'bg-accent'
                  }`}
                />
                <span>{isImageExplicitSkipped ? '已跳过 · 待生成' : '待生成画面'}</span>
              </span>

              <p
                title={plannedPromptText}
                className="line-clamp-3 max-w-full text-[11.5px] leading-relaxed text-fg-muted"
              >
                {plannedPromptText}
              </p>

              {canMutateNode && (
                <div
                  onPointerDown={(e) => e.stopPropagation()}
                  onClick={(e) => e.stopPropagation()}
                  className="nodrag flex flex-col items-center gap-1.5"
                >
                  <button
                    type="button"
                    onClick={() => void handleRunGenerate()}
                    className="lm-press inline-flex h-7 items-center gap-1.5 rounded-full bg-cta px-3.5 text-[12px] font-medium text-cta-fg shadow-lm-cta transition-colors hover:bg-cta-hover cursor-pointer"
                  >
                    <Sparkles className="h-3 w-3 shrink-0" strokeWidth={2} />
                    <span>立即生成</span>
                  </button>
                  <button
                    type="button"
                    onClick={() => fileUploadInputRef.current?.click()}
                    className="text-[11px] text-fg-faint transition-colors hover:text-fg-muted hover:underline cursor-pointer"
                  >
                    或上传本地图片
                  </button>
                </div>
              )}
            </div>
          ) : (
            <div className="flex flex-col items-center justify-center gap-2 px-4 text-center select-none">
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
            <div
              title={runtime?.message}
              className={`pointer-events-none absolute bottom-2 left-2 z-20 inline-flex max-w-[calc(100%-16px)] items-center gap-1.5 rounded-[6px] border px-2 py-0.5 text-[11px] font-medium tabular-nums shadow-lm-sm ${
                (status === 'generating' || status === 'queued') && runtime?.gracefulLanding
                  ? 'border-warn/35 bg-elevated/95 text-amber-800 dark:text-warn'
                  : 'border-line-strong bg-elevated/95 text-fg'
              }`}
            >
              <span
                className={`h-1.5 w-1.5 shrink-0 rounded-full animate-pulse ${
                  (status === 'generating' || status === 'queued') && runtime?.gracefulLanding
                    ? 'bg-warn'
                    : 'bg-accent'
                }`}
              />
              <span className="truncate">
                {(status === 'generating' || status === 'queued') && runtime?.gracefulLanding
                  ? '收尾落盘中（已停后续）'
                  : `生成中 ${Math.max(8, progress)}%`}
              </span>
            </div>
          )}

          {status === 'failed' && !isBusy && (
            <NodeErrorBanner
              message={runtime?.message || data.output?.error || '生成失败'}
              canRetry={canMutateNode}
              onRetry={() => void handleRunGenerate()}
            />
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
          } text-fg shadow-lm-lg transition-[opacity,translate] ${
            bottomComposerPresence.active
              ? 'translate-y-0 opacity-100 duration-180'
              : 'pointer-events-none -translate-y-1.5 opacity-0 duration-120'
          }`}
        >
          <div>
            <NodeUpstreamRefStrip
              upstreamRefs={upstreamRefs}
              showIndices
              indexBadgeModalities={IMAGE_INDEX_BADGE_MODALITIES}
              imageIndexPrefix="图"
              explicitImageUrls={effectiveExplicitImageUrls}
              maxImages={
                isLayerDecomp
                  ? 1
                  : !hasContent && data.params?.mask_url
                    ? Math.max(1, modelCaps.maxImages - 1)
                    : modelCaps.maxImages
              }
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
              addButtonTitle={`在画布中多选文本/图片节点作为参考（当前模型最多 ${isLayerDecomp ? 1 : modelCaps.maxImages} 张参考图）`}
              countLabel={
                refImageCount > 0
                  ? `参考图 ${refImageCount}/${isLayerDecomp ? 1 : modelCaps.maxImages} 张`
                  : null
              }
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
                  if (e.key === 'Enter' && !e.shiftKey && !e.nativeEvent.isComposing) {
                    e.preventDefault();
                    void handleRunGenerate();
                  }
                }}
                rows={toolbarLayout.isCompactZoom ? 2 : 3}
                placeholder={
                  isLayerDecomp
                    ? '图层拆解模式（留空可自动全图拆层，或输入定向拆解指令）'
                    : '输入画面描述，输入 @ 引用角色或节点'
                }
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
                  <div className={`${menuPopDirectionCls} nodrag nopan absolute left-0 z-50 max-h-[340px] w-[284px] max-w-[calc(var(--lumen-stage-w,100vw)-112px)] overflow-y-auto overscroll-contain rounded-[12px] border border-line-strong bg-elevated p-1.5 shadow-lm-lg`}>
                    {(() => {
                      const { effectiveRefImgCount, sourceMimeType } =
                        resolveSingleImageSourceMime();
                      return IMAGE_MODELS.map((m) => {
                        const isSel = m.id === selectedModel;
                        const clampedCandRes = clampImageResolutionForModel(
                          resolution,
                          m.id,
                          '2K',
                        );
                        const switchBlockReason = isSel
                          ? null
                          : getImageModelSwitchBlockReason(
                              m.id,
                              {
                                ...(data.params ?? {}),
                                ratio,
                                size: clampedCandRes,
                                resolution: clampedCandRes,
                              },
                              effectiveRefImgCount,
                              {
                                prompt: localPrompt || data.prompt || '',
                                ...(sourceMimeType ? { sourceMimeType } : {}),
                              },
                            );
                        const isProviderReady =
                          !providerStatus.loaded ||
                          isNodeModelProviderConfigured('image', m.id, providerStatus);
                        const missingHint = !isProviderReady
                          ? getMissingProviderHintForNodeModel('image', m.id)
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
                              <Check
                                className="h-3.5 w-3.5 shrink-0 text-accent"
                                strokeWidth={2}
                              />
                            )}
                          </button>
                        );
                      });
                    })()}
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
                  <div className={`${menuPopDirectionCls} absolute left-0 z-50 w-[316px] max-w-[calc(var(--lumen-stage-w,100vw)-112px)] rounded-[12px] border border-line-strong bg-elevated p-3 shadow-lm-lg`}>
                    <div className="mb-1.5 flex items-center justify-between text-[11px] font-medium text-fg-faint">
                      <span>分辨率</span>
                      {!availableResolutions.includes('4K') && (
                        <span className="text-[10px]">
                          当前模型最高支持{' '}
                          {availableResolutions[availableResolutions.length - 1] ?? '2K'}
                        </span>
                      )}
                    </div>
                    <div
                      className={`mb-3 grid gap-1 rounded-[8px] border border-line bg-control p-0.5 ${
                        availableResolutions.length === 4
                          ? 'grid-cols-4'
                          : availableResolutions.length === 2
                            ? 'grid-cols-2'
                            : 'grid-cols-3'
                      }`}
                    >
                      {availableResolutions.map((resOpt) => {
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

              {isLayerDecomp && (
                <button
                  type="button"
                  title="当前为图层拆解模式（点击关闭）"
                  onClick={() => {
                    const nextParams: Record<string, unknown> = { ...(data.params ?? {}) };
                    delete nextParams.layer_decomposition;
                    delete nextParams.layer_decomposition_options;
                    delete nextParams.max_images;
                    delete nextParams.layer_max_images;
                    delete nextParams.text_recognition;
                    void updateNodeData(id, { params: nextParams });
                    showToast('已关闭图层拆解模式', 'info');
                  }}
                  className="inline-flex h-[26px] items-center gap-1 rounded-[6px] border border-accent/35 bg-accent-soft px-2 text-[11px] font-medium text-accent transition-colors hover:bg-accent/20 cursor-pointer"
                >
                  <Layers className="h-3 w-3 shrink-0" strokeWidth={1.75} />
                  <span>图层拆解</span>
                  <X className="h-3 w-3 shrink-0 opacity-75" strokeWidth={2} />
                </button>
              )}

              {isTransparentBg && (
                <button
                  type="button"
                  title="当前为透明底输出模式（点击关闭）"
                  onClick={() => {
                    const nextParams: Record<string, unknown> = { ...(data.params ?? {}) };
                    delete nextParams.transparent_bg;
                    if (String(nextParams.background ?? '').trim().toLowerCase() === 'transparent') {
                      delete nextParams.background;
                    }
                    void updateNodeData(id, { params: nextParams });
                    showToast('已关闭透明底模式', 'info');
                  }}
                  className="inline-flex h-[26px] items-center gap-1 rounded-[6px] border border-accent/35 bg-accent-soft px-2 text-[11px] font-medium text-accent transition-colors hover:bg-accent/20 cursor-pointer"
                >
                  <Scissors className="h-3 w-3 shrink-0" strokeWidth={1.75} />
                  <span>透明底</span>
                  <X className="h-3 w-3 shrink-0 opacity-75" strokeWidth={2} />
                </button>
              )}
            </div>

            <NodeComposerVoiceSendControls
              dictating={dictating}
              onToggleDictation={toggleDictation}
              isBusy={isBusy}
              hasPrompt={isLayerDecomp || Boolean(localPrompt.trim() || (data.prompt ?? '').trim())}
              sendTitle={isLayerDecomp ? '开始图层拆解 (Enter)' : '生成图片 (Enter)'}
              onSend={() => void handleRunGenerate()}
              polishing={polishing}
              onPolish={() => void handlePolishPrompt()}
              canUndoPolish={prePolishPrompt !== null && localPrompt !== prePolishPrompt}
              onUndoPolish={handleUndoPolish}
            />
          </div>
        </div>
      </NodeToolbar>
      )}

      {ctxMenuPortal}
    </div>
  );
}

export const ImageMediaNode = memo(ImageMediaNodeComponent);
