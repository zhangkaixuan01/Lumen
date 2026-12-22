import { type DragEvent, memo, useEffect, useMemo, useRef, useState } from 'react';
import { NodeToolbar, Position, useStore, type NodeProps } from '@xyflow/react';
import {
  ArrowLeftRight,
  ArrowUp,
  AudioLines,
  Camera,
  Captions,
  Check,
  ChevronDown,
  ChevronRight,
  Clapperboard,
  Film,
  Globe,
  ImagePlus,
  Info,
  Loader2,
  Plus,
  Scissors,
  Sparkles,
  StepForward,
  Upload,
  Video,
  Volume2,
  VolumeX,
  Wand2,
  X,
  Zap,
} from 'lucide-react';
import {
  cancelNodeGenerationApi,
  clipVideoNodeApi,
  executeNodeDirect,
  fetchCanvasDetail,
  polishNodePromptApi,
  saveNodeToAssetsApi,
  updateCanvasEdgeApi,
  uploadAssetFile,
} from '@/api';
import { buildUploadedNodeOutput, downloadMediaFile } from '@/api/library';
import { resolveActiveCanvasUploadSpace } from '@/lib/canvasUpload';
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
  fitNaturalMediaDims,
  isLowDetailSelector,
  resolveNodePinColors,
  useIsSingleSelected,
  useNodeSpeechDictation,
  useUpstreamNodeRefs,
  VIDEO_LEFT_CONTEXT_ITEMS,
  VIDEO_RIGHT_GENERATE_ITEMS,
  VIDEO_SEEDANCE20_LEFT_CONTEXT_ITEMS,
} from '@/components/canvas/nodes/shared/nodeConstants';
import { useToolbarViewportLayout } from '@/components/canvas/nodes/shared/useClampedToolbarOffset';
import { useNodeMention } from '@/components/canvas/nodes/shared/useNodeMention';
import { AtMentionMenu } from '@/components/common/AtMentionMenu';
import { Badge, Chip, SegmentedControl, Switch } from '@/components/ui';
import {
  clampVideoDurationForModel,
  clampVideoRatioForModel,
  clampVideoResolutionForModel,
  formatVideoRatioLabel,
  getMissingProviderHintForNodeModel,
  getShortNodeModelLabel,
  getVideoDurationPresetsForModel,
  getVideoModelCapabilities,
  getVideoRatioSpec,
  isHappyWanVideoModel,
  isKeyframeOnlyVideoModel,
  isKling45VideoModel,
  isKlingOmniVideoModel,
  isKlingVideoModel,
  isMiniMaxH3Model,
  isMiniMaxHailuo23FastModel,
  isMiniMaxHailuo23Model,
  isNodeModelProviderConfigured,
  isSeedance20Model,
  isSeedance25FlagshipModel,
  isSeedance25FlashModel,
  isSeedanceFlagshipModel,
  isSeedanceVideoModel,
  isWan22S2vModel,
  isWan30VideoModel,
  resolveCanonicalNodeModel,
  VIDEO_MODELS,
  VIDEO_RATIO_SPECS,
  type VideoMode,
  type VideoModelMeta,
  type VideoRatio,
  type VideoResolution,
} from '@/config/models';
import { getVideoModelRefBlockReason } from '@/lib/connectionValidator';
import { useEscapeLayer } from '@/hooks/useEscapeLayer';
import { usePresence } from '@/hooks/usePresence';
import { useI18n } from '@/lib/i18n';
import { LAYERS } from '@/lib/layers';
import { extractMediaUrlStrings } from '@/lib/mediaParams';
import {
  captureVideoFrameToFile,
  getCachedVideoPosterSnapshot,
  hasRealVideoPosterUrl,
  requestVideoPosterSnapshot,
  validateMediaUploadFile,
} from '@/lib/mediaTools';
import { hasMatchedCharacterCardImage } from '@/lib/templateSerializer';
import {
  enqueueNodeMutation,
  mergeActiveCharacterCards,
  runWithoutTemporalHistory,
  useCanvasStore,
} from '@/store/useCanvasStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import type {
  CharacterCardItem,
  LumenEdgeData,
  LumenMediaNode,
  MediaNodeData,
  NodeModality,
  NodeStatus,
  PinColor,
} from '@/types/canvas';

export type { VideoMode, VideoRatio, VideoResolution };

const EMPTY_VIDEO_CHARACTER_CARDS: CharacterCardItem[] = [];

function formatVideoResolutionDisplay(rawRes: string): string {
  const lower = rawRes.trim().toLowerCase();
  if (lower === '4k') return '4K';
  if (lower === '2k') return '2K';
  if (lower === '1080p') return '1080P';
  if (lower === '768p') return '768P';
  if (lower === '720p') return '720P';
  if (lower === '480p') return '480P';
  return rawRes.toUpperCase();
}

function deriveVideoResolutionLabel(width: number, height: number): string {
  if (!Number.isFinite(width) || !Number.isFinite(height) || width <= 0 || height <= 0) {
    return '';
  }
  const shortSide = Math.min(width, height);
  if (shortSide >= 2100) return '4K';
  if (shortSide >= 1400) return '2K';
  if (shortSide >= 1000) return '1080P';
  if (shortSide >= 750) return '768P';
  if (shortSide >= 680) return '720P';
  if (shortSide >= 460) return '480P';
  return `${Math.round(shortSide)}P`;
}

function formatBusyElapsed(seconds: number): string {
  const safe = Math.max(0, Math.floor(seconds));
  if (safe < 60) return `${safe}s`;
  const m = Math.floor(safe / 60);
  const s = safe % 60;
  return `${m}m ${String(s).padStart(2, '0')}s`;
}

/**
 * Ephemeral hover-preview `<video>` mounted ONLY while the user hovers a VideoMediaNode card
 * (`FE-C-P0-4`). Immediately tears down `src` + `load()` on unmount so idle video cards hold
 * zero Chromium `WebMediaPlayer` decoders in GPU/system memory.
 */
function HoverPreviewVideo({
  src,
  poster,
  onMeta,
}: {
  src: string;
  poster?: string;
  onMeta: (duration: number, videoWidth: number, videoHeight: number) => void;
}) {
  const videoRef = useRef<HTMLVideoElement | null>(null);

  useEffect(() => {
    const el = videoRef.current;
    if (!el) return;
    if (el.getAttribute('src') !== src) {
      el.src = src;
    }
    void el.play().catch(() => {});
    return () => {
      try {
        el.pause();
        el.removeAttribute('src');
        el.load();
      } catch {
        // ignore decoder teardown errors
      }
    };
  }, [src]);

  return (
    <video
      ref={videoRef}
      poster={poster}
      preload="metadata"
      autoPlay
      muted
      loop
      playsInline
      onLoadedMetadata={(e) => {
        onMeta(
          e.currentTarget.duration,
          e.currentTarget.videoWidth,
          e.currentTarget.videoHeight,
        );
      }}
      className="absolute inset-0 h-full w-full object-cover select-none"
    />
  );
}

const ALL_VIDEO_INDEX_BADGES: readonly NodeModality[] = ['image', 'video', 'audio'];
const NO_INDEX_BADGES: readonly NodeModality[] = [];

const VIDEO_OUTPUT_FORMAT_OPTIONS = [
  { value: 'mp4', label: 'MP4 (推荐)' },
  { value: 'mov', label: 'MOV' },
] as const;

interface FrameRefItem {
  url: string;
  title: string;
  sourceNodeId?: string;
  edgeId?: string;
}

function sameFrameRef(a: FrameRefItem | null, b: FrameRefItem | null): boolean {
  if (a === b) return true;
  if (!a || !b) return false;
  return (
    a.url === b.url &&
    a.title === b.title &&
    a.sourceNodeId === b.sourceNodeId &&
    a.edgeId === b.edgeId
  );
}

function isExplicitNonKeyframeVideoMode(rawMode: unknown): boolean {
  return rawMode === 'reference' || rawMode === 'edit' || rawMode === 'extend';
}

function resolveVideoModeFromParams(
  params: Record<string, unknown> | undefined,
  hasSlottedKeyframeEdge = false,
): VideoMode {
  const rawMode = String(params?.video_mode ?? '').trim().toLowerCase();
  const rawOmni = String(params?.omni_reference_task_type ?? '').trim().toLowerCase();
  if (rawMode === 'first_last') return 'first_last';
  if (rawMode === 'edit' || (!rawMode && rawOmni === 'edit')) return 'edit';
  if (rawMode === 'extend' || (!rawMode && rawOmni === 'extend')) return 'extend';
  if (rawMode === 'reference') return 'reference';
  const hasParamFrameUrl =
    (typeof params?.first_frame_url === 'string' && Boolean(params.first_frame_url)) ||
    (typeof params?.last_frame_url === 'string' && Boolean(params.last_frame_url));
  if (hasSlottedKeyframeEdge || hasParamFrameUrl) return 'first_last';
  return 'reference';
}

function stripFrontendOnlyEdgeMeta(data?: LumenEdgeData | Record<string, unknown>): Record<string, unknown> {
  const next: Record<string, unknown> = { ...(data ?? {}) };
  delete next.created_at;
  return next;
}

function syncIncomingEdgeSlotInStore(
  targetNodeId: string,
  ref: { edgeId?: string; sourceNodeId?: string },
  slot: LumenEdgeData['slot'] | null,
): void {
  if (!ref.edgeId && !ref.sourceNodeId) return;
  const edgesToPersist: { id: string; nextMeta: Record<string, unknown> }[] = [];
  const nextSlot = slot ?? null;
  runWithoutTemporalHistory(() => {
    useCanvasStore.setState((s) => ({
      edges: s.edges.map((e) => {
        if (e.target !== targetNodeId) return e;
        const matched = ref.edgeId
          ? e.id === ref.edgeId
          : Boolean(ref.sourceNodeId && e.source === ref.sourceNodeId);
        const curSlot = e.data?.slot ?? null;
        if (!matched || curSlot === nextSlot) return e;
        const nextData: LumenEdgeData = { ...(e.data ?? {}) };
        if (nextSlot === null) {
          delete nextData.slot;
        } else {
          nextData.slot = nextSlot;
        }
        edgesToPersist.push({
          id: e.id,
          nextMeta: { ...stripFrontendOnlyEdgeMeta(e.data), slot: nextSlot },
        });
        return {
          ...e,
          data: nextData,
        };
      }),
    }));
  });
  const { activeCanvasId, canEditActiveCanvas } = useCanvasStore.getState();
  if (activeCanvasId && canEditActiveCanvas && edgesToPersist.length > 0) {
    for (const item of edgesToPersist) {
      void enqueueNodeMutation(targetNodeId, () =>
        updateCanvasEdgeApi(activeCanvasId, item.id, {
          edge_meta: item.nextMeta,
        }),
      );
    }
  }
}

function VideoModelIcon({ accent }: { accent: VideoModelMeta['accent'] }) {
  if (accent === 'flash' || accent === 'prime') {
    return <Zap className="h-3.5 w-3.5 shrink-0 text-warn" strokeWidth={1.75} />;
  }
  if (accent === 'classic' || accent === 'happywan') {
    return <Sparkles className="h-3.5 w-3.5 shrink-0 text-mod-video" strokeWidth={1.75} />;
  }
  return <Film className="h-3.5 w-3.5 shrink-0 text-accent" strokeWidth={1.75} />;
}

function KeyframeSlotPill({
  slotLabel,
  frame,
  onPick,
  onClear,
}: {
  slotLabel: '首帧' | '尾帧';
  frame: FrameRefItem | null;
  onPick: () => void;
  onClear: () => void;
}) {
  if (!frame) {
    return (
      <button
        type="button"
        onClick={onPick}
        title={`从画布选择图片作为${slotLabel}`}
        className="inline-flex h-7 items-center gap-1.5 rounded-[6px] border border-dashed border-line-strong bg-panel/75 px-2.5 text-[12px] font-medium text-fg-muted transition-colors hover:border-accent/50 hover:bg-panel hover:text-fg cursor-pointer"
      >
        <Plus className="h-3.5 w-3.5 shrink-0 text-fg-faint" strokeWidth={1.75} />
        <span>{slotLabel}</span>
      </button>
    );
  }

  return (
    <div className="group/kslot relative inline-flex h-7 items-center gap-1.5 rounded-[6px] border border-line bg-panel pr-1 pl-1 text-[12px]">
      <button
        type="button"
        onClick={onPick}
        title={`点击更换${slotLabel}（当前：@${frame.title}）`}
        className="inline-flex min-w-0 items-center gap-1.5 text-left cursor-pointer"
      >
        <span className="h-5 w-5 shrink-0 overflow-hidden rounded-[4px] border border-line bg-control">
          <img
            src={frame.url}
            alt={slotLabel}
            draggable={false}
            className="h-full w-full object-cover select-none"
          />
        </span>
        <span className="font-medium text-fg">{slotLabel}</span>
        {frame.title && frame.title !== slotLabel && (
          <span className="max-w-[72px] truncate text-[11px] text-fg-muted">
            {frame.title}
          </span>
        )}
      </button>

      <button
        type="button"
        title={`移除${slotLabel}`}
        onClick={(e) => {
          e.stopPropagation();
          onClear();
        }}
        className="flex h-5 w-5 shrink-0 items-center justify-center rounded-[4px] text-fg-faint transition-colors hover:bg-danger/15 hover:text-danger cursor-pointer"
      >
        <X className="h-3 w-3" strokeWidth={1.75} />
      </button>

      <div
        style={{ zIndex: LAYERS.INLINE_POPOVER }}
        className="pointer-events-none absolute bottom-full left-0 mb-2 translate-y-1 opacity-0 transition-[opacity,translate] duration-150 group-hover/kslot:translate-y-0 group-hover/kslot:opacity-100"
      >
        <div className="relative w-[184px] overflow-hidden rounded-[10px] border border-line-strong bg-elevated shadow-lm-md">
          <img
            src={frame.url}
            alt={frame.title}
            className="max-h-[132px] w-full object-cover"
          />
          <div className="border-t border-line bg-elevated px-2.5 py-1.5">
            <span className="block truncate text-[12px] font-medium text-fg">
              {slotLabel} · @{frame.title}
            </span>
          </div>
        </div>
      </div>
    </div>
  );
}

function isEligibleVideoDrag(dt: DataTransfer): boolean {
  if (!dt.types.includes('Files')) return false;
  const item = dt.items?.[0];
  if (!item || !item.type) return true;
  return item.type.toLowerCase().startsWith('video/');
}

function VideoMediaNodeComponent({ id, data, selected, dragging }: NodeProps<LumenMediaNode>) {
  const isLowDetail = useStore(isLowDetailSelector);
  const isSingleSelected = useIsSingleSelected(selected);

  const [leftBranchOpen, setLeftBranchOpen] = useState(false);
  const [rightBranchOpen, setRightBranchOpen] = useState(false);
  const videoUrl = data.output?.url || '';
  const rawPosterUrl = data.output?.thumbnail_url || '';
  const previewSrc = rawPosterUrl || videoUrl;
  const hasVideo = Boolean(previewSrc);
  const isRealVideo =
    Boolean(videoUrl) &&
    (data.output?.mime_type?.startsWith('video/') ||
      /^blob:/i.test(videoUrl) ||
      /\.(mp4|mov|webm|m4v)(\?|$)/i.test(videoUrl));
  const hasRealPoster = hasRealVideoPosterUrl(rawPosterUrl, videoUrl);
  const versions = data.output?.versions ?? [];
  const rawOutputMeta = data.output as Record<string, unknown> | undefined;
  const versionsCount =
    typeof rawOutputMeta?.versions_count === 'number' ? rawOutputMeta.versions_count : undefined;
  const versionsTrimmed = Boolean(rawOutputMeta?.versions_trimmed);
  const activeVersion = data.output?.active_version ?? versions.length;
  const activeVerItem =
    versions.find((v) => v.version === activeVersion) ?? versions[versions.length - 1];
  const isUploadedVideo =
    hasVideo &&
    (Boolean(data.params?.is_uploaded) ||
      data.params?.source === 'upload' ||
      rawOutputMeta?.source === 'upload' ||
      Boolean(rawOutputMeta?.is_uploaded) ||
      Boolean(
        activeVerItem?.prompt &&
          /^(本地上传|拖入上传|粘贴上传|上传素材):/.test(activeVerItem.prompt),
      ));
  const rawTimelineSpec = useMemo<Record<string, unknown> | null>(() => {
    if (data.timelineSpec && typeof data.timelineSpec === 'object') return data.timelineSpec;
    const pSpec = data.params?.timeline_spec;
    if (pSpec && typeof pSpec === 'object') return pSpec as Record<string, unknown>;
    const cfg = (data as Record<string, unknown>).config;
    if (cfg && typeof cfg === 'object') {
      const cSpec = (cfg as Record<string, unknown>).timeline_spec;
      if (cSpec && typeof cSpec === 'object') return cSpec as Record<string, unknown>;
    }
    return null;
  }, [data]);
  const hasTimelineSpec = Boolean(rawTimelineSpec && Array.isArray(rawTimelineSpec.video_clips));
  const timelineVideoCount = Array.isArray(rawTimelineSpec?.video_clips)
    ? rawTimelineSpec.video_clips.length
    : 0;
  const timelineRevision =
    typeof rawTimelineSpec?.revision === 'number' && Number.isFinite(rawTimelineSpec.revision)
      ? Math.max(0, Math.round(rawTimelineSpec.revision))
      : 0;
  const refPick = useNodeRefPickState(id, 'video', hasVideo);
  const canEditActiveCanvas = useCanvasStore((s) => s.canEditActiveCanvas);

  const { runtime, status, progress, isWaitingApproval, isBusy, lockedByAgent } =
    useNodeApprovalState(id, hasVideo);
  const canMutateNode = canEditActiveCanvas && !data.locked && !lockedByAgent;

  const toolbarPresence = usePresence(
    (hasVideo || hasTimelineSpec) &&
      isSingleSelected &&
      !leftBranchOpen &&
      !rightBranchOpen &&
      !refPick.active,
    160,
  );
  const canEditVideoDictation =
    canEditActiveCanvas &&
    !data.locked &&
    !lockedByAgent &&
    isSingleSelected &&
    !leftBranchOpen &&
    !rightBranchOpen &&
    !isUploadedVideo &&
    !hasTimelineSpec &&
    !refPick.active;
  const bottomComposerPresence = usePresence(canEditVideoDictation, 160);
  const isHighlighted = useRuntimeStore((s) => s.highlightedNodeId === id);
  const isFlashing = useRuntimeStore((s) => Boolean(s.flashingNodeIds[id]));
  const setNodeRuntime = useRuntimeStore((s) => s.setNodeRuntime);
  const openFullscreenNode = useRuntimeStore((s) => s.openFullscreenNode);
  const openVideoStudio = useRuntimeStore((s) => s.openVideoStudio);
  const openStoryboardPlayer = useRuntimeStore((s) => s.openStoryboardPlayer);
  const setLocalEditingNodeId = useRuntimeStore((s) => s.setLocalEditingNodeId);
  const showToast = useRuntimeStore((s) => s.showToast);
  const pulseHighlightNode = useRuntimeStore((s) => s.pulseHighlightNode);
  const requestViewportFocus = useRuntimeStore((s) => s.requestViewportFocus);
  const setComposerBanner = useRuntimeStore((s) => s.setComposerBanner);
  const startRefPickSession = useRuntimeStore((s) => s.startRefPickSession);
  const providerStatus = useRuntimeStore((s) => s.providerStatus);
  const openSettingsModal = useRuntimeStore((s) => s.openSettingsModal);

  const updateNodeData = useCanvasStore((s) => s.updateNodeData);
  const persistNodeSize = useCanvasStore((s) => s.persistNodeSize);
  const branchDownstreamNode = useCanvasStore((s) => s.branchDownstreamNode);
  const removeEdge = useCanvasStore((s) => s.removeEdge);

  const { t } = useI18n();

  // Composer state
  const [localPrompt, setLocalPrompt] = useState(data.prompt ?? '');
  const [polishing, setPolishing] = useState(false);
  const [prePolishPrompt, setPrePolishPrompt] = useState<string | null>(null);
  const [continuingLastFrame, setContinuingLastFrame] = useState(false);
  const [extractingAudio, setExtractingAudio] = useState(false);
  const [cancellingGen, setCancellingGen] = useState(false);
  const [probedResolution, setProbedResolution] = useState<string>('');
  const [busyElapsedSec, setBusyElapsedSec] = useState<number>(0);
  const busyStartMsRef = useRef<number | null>(null);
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

  // Poster-first lazy snapshot extraction & 180ms hover-intent <video> mount (`FE-C-P0-4` + `P1-6`)
  const [extractedPosterUrl, setExtractedPosterUrl] = useState<string | null>(() =>
    !hasRealPoster && isRealVideo && videoUrl
      ? (getCachedVideoPosterSnapshot(videoUrl) ?? null)
      : null,
  );
  const [hoverPreviewVideo, setHoverPreviewVideo] = useState(false);
  const hoverIntentTimerRef = useRef<number | null>(null);

  const clearHoverIntentTimer = () => {
    if (hoverIntentTimerRef.current !== null) {
      window.clearTimeout(hoverIntentTimerRef.current);
      hoverIntentTimerRef.current = null;
    }
  };

  useEffect(() => {
    return () => {
      if (hoverIntentTimerRef.current !== null) {
        window.clearTimeout(hoverIntentTimerRef.current);
        hoverIntentTimerRef.current = null;
      }
    };
  }, []);

  useEffect(() => {
    if (hasRealPoster || !isRealVideo || !videoUrl) {
      setExtractedPosterUrl(null);
      return;
    }
    const cached = getCachedVideoPosterSnapshot(videoUrl);
    if (cached !== undefined) {
      setExtractedPosterUrl(cached);
      return;
    }
    let cancelled = false;
    void requestVideoPosterSnapshot(videoUrl).then((snap) => {
      if (!cancelled) {
        setExtractedPosterUrl(snap);
      }
    });
    return () => {
      cancelled = true;
    };
  }, [hasRealPoster, isRealVideo, videoUrl]);

  useEffect(() => {
    if (dragging || isLowDetail) {
      clearHoverIntentTimer();
      setHoverPreviewVideo(false);
    }
  }, [dragging, isLowDetail]);

  const effectivePosterUrl = hasRealPoster
    ? rawPosterUrl
    : extractedPosterUrl || (!isRealVideo ? previewSrc : '');

  const upstreamRefs = useUpstreamNodeRefs(id, true);
  const folderCharacterCards = useCanvasStore((s) =>
    isSingleSelected ? s.folderCharacterCards : EMPTY_VIDEO_CHARACTER_CARDS,
  );
  const canvasCharacterCards = useCanvasStore((s) =>
    isSingleSelected ? s.canvasCharacterCards : EMPTY_VIDEO_CHARACTER_CARDS,
  );
  const upstreamVideoFrameSig = useMemo(() => {
    let sig = '';
    for (let i = 0; i < upstreamRefs.length; i += 1) {
      const r = upstreamRefs[i];
      if (
        r.modality === 'video' &&
        (r.slot === 'first_frame' || r.slot === 'last_frame')
      ) {
        sig += `${r.edgeId}:${r.slot}:${r.lastFrameUrl ?? ''}:${r.thumb}:${r.url}|`;
      }
    }
    return sig;
  }, [upstreamRefs]);

  const hasSlottedIncomingKeyframe = useMemo(
    () =>
      upstreamRefs.some(
        (r) =>
          (r.modality === 'image' || r.modality === 'video') &&
          (r.slot === 'first_frame' || r.slot === 'last_frame'),
      ),
    [upstreamRefs],
  );

  const [selectedModel, setSelectedModel] = useState(() =>
    resolveCanonicalNodeModel('video', data.model),
  );
  const modelCaps = getVideoModelCapabilities(selectedModel);
  const isAudioLipSyncMode =
    isWan22S2vModel(selectedModel) || Boolean(modelCaps.isAudioDrivenLipSync);
  const activeLeftContextItems = useMemo(() => {
    if (isAudioLipSyncMode) {
      return VIDEO_LEFT_CONTEXT_ITEMS.filter(
        (it) => it.modality === 'image' || it.modality === 'audio',
      );
    }
    if (isSeedance20Model(selectedModel)) {
      return VIDEO_SEEDANCE20_LEFT_CONTEXT_ITEMS;
    }
    return VIDEO_LEFT_CONTEXT_ITEMS.filter((it) => {
      if (it.modality === 'text') return modelCaps.requiresPrompt !== false;
      if (it.modality === 'image') return modelCaps.maxImages > 0;
      if (it.modality === 'video') return modelCaps.maxVideos > 0;
      if (it.modality === 'audio') return modelCaps.maxAudios > 0;
      return true;
    });
  }, [
    isAudioLipSyncMode,
    selectedModel,
    modelCaps.requiresPrompt,
    modelCaps.maxImages,
    modelCaps.maxVideos,
    modelCaps.maxAudios,
  ]);
  const allowedVideoRefModalities = useMemo(
    () => activeLeftContextItems.map((it) => it.modality),
    [activeLeftContextItems],
  );
  const [videoMode, setVideoMode] = useState<VideoMode>(() => {
    const canon = resolveCanonicalNodeModel('video', data.model);
    if (isWan22S2vModel(canon)) return 'reference';
    if (isKeyframeOnlyVideoModel(canon)) return 'first_last';
    return resolveVideoModeFromParams(data.params, hasSlottedIncomingKeyframe);
  });
  const [ratio, setRatio] = useState<VideoRatio>(() =>
    clampVideoRatioForModel(
      getVideoRatioSpec(data.params?.ratio ?? data.output?.ratio).ratio,
      resolveCanonicalNodeModel('video', data.model),
    ),
  );
  const [naturalSize, setNaturalSize] = useState<{ w: number; h: number } | null>(
    data.cardWidth && data.cardHeight && hasVideo
      ? { w: data.cardWidth, h: data.cardHeight }
      : null,
  );
  const [resolution, setResolution] = useState<VideoResolution>(() => {
    const canon = resolveCanonicalNodeModel('video', data.model);
    const defaultRes = getVideoModelCapabilities(canon).supportsDraft ? '480p' : '720p';
    return clampVideoResolutionForModel(data.params?.resolution, canon, defaultRes);
  });
  const [duration, setDuration] = useState<number>(() => {
    const canon = resolveCanonicalNodeModel('video', data.model);
    const defaultRes = getVideoModelCapabilities(canon).supportsDraft ? '480p' : '720p';
    const initRes = clampVideoResolutionForModel(data.params?.resolution, canon, defaultRes);
    return clampVideoDurationForModel(data.params?.duration, canon, initRes);
  });
  const [audioOn, setAudioOn] = useState<boolean>(
    data.params?.generate_audio !== undefined ? Boolean(data.params.generate_audio) : true,
  );
  const [outputFormat, setOutputFormat] = useState<'mp4' | 'mov'>(() =>
    String(data.params?.output_format ?? '').trim().toLowerCase() === 'mov' ? 'mov' : 'mp4',
  );
  const [webSearchOn, setWebSearchOn] = useState<boolean>(() => Boolean(data.params?.web_search));
  const [advancedOpen, setAdvancedOpen] = useState(false);
  const [firstFrame, setFirstFrame] = useState<FrameRefItem | null>(
    typeof data.params?.first_frame_url === 'string' && data.params.first_frame_url
      ? { url: data.params.first_frame_url, title: '首帧' }
      : null,
  );
  const [lastFrame, setLastFrame] = useState<FrameRefItem | null>(
    typeof data.params?.last_frame_url === 'string' && data.params.last_frame_url
      ? { url: data.params.last_frame_url, title: '尾帧' }
      : null,
  );

  // Popovers & menus
  const [modelMenuOpen, setModelMenuOpen] = useState(false);
  const [settingsMenuOpen, setSettingsMenuOpen] = useState(false);
  const [pinMenuOpen, setPinMenuOpen] = useState(false);
  const [versionMenuOpen, setVersionMenuOpen] = useState(false);
  const [ctxMenuPos, setCtxMenuPos] = useState<{ x: number; y: number } | null>(null);
  const [savedFlag, setSavedFlag] = useState(false);
  const [videoDuration, setVideoDuration] = useState<number>(0);
  const [isDragOver, setIsDragOver] = useState(false);

  useEffect(() => {
    clearHoverIntentTimer();
    setVideoDuration(0);
    setProbedResolution('');
    setHoverPreviewVideo(false);
  }, [videoUrl]);

  // Lightweight one-shot metadata probe for videos missing probed duration or resolution
  useEffect(() => {
    const needsDuration = !(Number(data.output?.duration) > 0) && videoDuration <= 0;
    const needsResolution = !(
      typeof data.output?.resolution === 'string' && data.output.resolution.trim()
    ) && !probedResolution;
    if (!hasVideo || !isRealVideo || !videoUrl || isLowDetail || (!needsDuration && !needsResolution)) {
      return;
    }
    let cancelled = false;
    const probeEl = document.createElement('video');
    probeEl.preload = 'metadata';
    probeEl.muted = true;
    probeEl.playsInline = true;
    const cleanupProbe = () => {
      probeEl.onloadedmetadata = null;
      probeEl.onerror = null;
      try {
        probeEl.removeAttribute('src');
        probeEl.load();
      } catch {
        // ignore decoder teardown errors
      }
    };
    probeEl.onloadedmetadata = () => {
      if (cancelled) {
        cleanupProbe();
        return;
      }
      const dur = probeEl.duration;
      const vw = probeEl.videoWidth;
      const vh = probeEl.videoHeight;
      if (Number.isFinite(dur) && dur > 0) {
        setVideoDuration(dur);
      }
      if (vw > 0 && vh > 0) {
        const resLbl = deriveVideoResolutionLabel(vw, vh);
        if (resLbl) setProbedResolution(resLbl);
        const fitted = fitNaturalMediaDims(vw, vh, { w: 336, h: 189 });
        setNaturalSize((prev) =>
          !prev || Math.abs(prev.w - fitted.w) > 2 || Math.abs(prev.h - fitted.h) > 2
            ? fitted
            : prev,
        );
      }
      cleanupProbe();
    };
    probeEl.onerror = () => {
      cleanupProbe();
    };
    probeEl.src = videoUrl;
    return () => {
      cancelled = true;
      cleanupProbe();
    };
  }, [
    hasVideo,
    isRealVideo,
    videoUrl,
    isLowDetail,
    data.output?.duration,
    data.output?.resolution,
    videoDuration,
    probedResolution,
  ]);

  const activeNodeTask = useRuntimeStore((s) => {
    for (let i = s.taskBoard.length - 1; i >= 0; i -= 1) {
      const t = s.taskBoard[i];
      if (
        t.targetNodeId === id &&
        (t.status === 'running' || t.status === 'ready' || t.status === 'pending')
      ) {
        return t;
      }
    }
    return undefined;
  });
  const runtimeMeta = runtime as
    | (typeof runtime & { stage?: string; startedAt?: number | string })
    | undefined;
  const activeTaskMeta = activeNodeTask as
    | (typeof activeNodeTask & { stage?: string; startedAt?: number | string })
    | undefined;
  const externalStartMs = useMemo(() => {
    const raw = runtimeMeta?.startedAt ?? activeTaskMeta?.startedAt;
    if (typeof raw === 'number' && Number.isFinite(raw) && raw > 0) {
      return raw < 1e12 ? raw * 1000 : raw;
    }
    if (typeof raw === 'string' && raw.trim()) {
      const parsed = Date.parse(raw);
      if (Number.isFinite(parsed) && parsed > 0) return parsed;
    }
    return null;
  }, [runtimeMeta?.startedAt, activeTaskMeta?.startedAt]);

  useEffect(() => {
    if (!isBusy) {
      busyStartMsRef.current = null;
      setBusyElapsedSec(0);
      return;
    }
    if (externalStartMs !== null) {
      busyStartMsRef.current = externalStartMs;
    } else if (busyStartMsRef.current === null) {
      busyStartMsRef.current = Date.now();
    }
    const tick = () => {
      const start = busyStartMsRef.current ?? Date.now();
      setBusyElapsedSec(Math.max(0, Math.floor((Date.now() - start) / 1000)));
    };
    tick();
    const timer = window.setInterval(tick, 1000);
    return () => window.clearInterval(timer);
  }, [isBusy, externalStartMs]);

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
  const fileUploadInputRef = useRef<HTMLInputElement | null>(null);
  const trackedFirstEdgeKeyRef = useRef<string | null>(null);
  const trackedLastEdgeKeyRef = useRef<string | null>(null);
  const lastRunWasDraftUpscaleRef = useRef<'1080p' | '4k' | null>(null);
  const draftUpscaleRollbackRef = useRef<{
    resolution: VideoResolution;
    params: Record<string, unknown>;
  } | null>(null);
  const prevParamsFirstUrlRef = useRef<string | null>(
    typeof data.params?.first_frame_url === 'string' && data.params.first_frame_url
      ? data.params.first_frame_url
      : null,
  );
  const prevParamsLastUrlRef = useRef<string | null>(
    typeof data.params?.last_frame_url === 'string' && data.params.last_frame_url
      ? data.params.last_frame_url
      : null,
  );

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
    allowedModalities: allowedVideoRefModalities,
  });

  const { dictating, toggleDictation, stopDictation } = useNodeSpeechDictation({
    getCurrentPrompt: () => localPromptRef.current,
    onTranscript: setUserPrompt,
    focusElement: () => promptInputRef.current?.focus(),
  });

  useEffect(() => {
    if (!canEditVideoDictation || isLowDetail || isAudioLipSyncMode) {
      stopDictation({ discardPending: true });
    }
    if (isAudioLipSyncMode) {
      setAtMatch(null);
      setSettingsMenuOpen(false);
    }
  }, [canEditVideoDictation, isLowDetail, isAudioLipSyncMode, stopDictation, setAtMatch]);

  useEffect(() => {
    if (document.activeElement !== promptInputRef.current) {
      const serverPrompt = data.prompt ?? '';
      promptDirtyRef.current = false;
      localPromptRef.current = serverPrompt;
      setLocalPrompt(serverPrompt);
    }
  }, [data.prompt]);

  useEffect(() => {
    setSelectedModel(resolveCanonicalNodeModel('video', data.model));
  }, [data.model]);

  useEffect(() => {
    const canon = resolveCanonicalNodeModel('video', data.model);
    const caps = getVideoModelCapabilities(canon);
    const nextRes = clampVideoResolutionForModel(
      data.params?.resolution,
      canon,
      caps.supportsDraft ? '480p' : '720p',
    );
    setVideoMode(
      isWan22S2vModel(canon) || caps.isAudioDrivenLipSync
        ? 'reference'
        : isKeyframeOnlyVideoModel(canon)
          ? 'first_last'
          : resolveVideoModeFromParams(data.params, hasSlottedIncomingKeyframe),
    );
    setRatio(
      clampVideoRatioForModel(
        getVideoRatioSpec(data.params?.ratio ?? data.output?.ratio).ratio,
        canon,
      ),
    );
    setResolution(nextRes);
    setDuration(clampVideoDurationForModel(data.params?.duration, canon, nextRes));
    setAudioOn(
      data.params?.generate_audio !== undefined ? Boolean(data.params.generate_audio) : true,
    );
    setOutputFormat(
      String(data.params?.output_format ?? '').trim().toLowerCase() === 'mov' ? 'mov' : 'mp4',
    );
    setWebSearchOn(Boolean(data.params?.web_search));
    const rawFirst = data.params?.first_frame_url;
    const firstUrl = typeof rawFirst === 'string' && rawFirst ? rawFirst : null;
    const firstUrlChangedExternally = firstUrl !== prevParamsFirstUrlRef.current;
    prevParamsFirstUrlRef.current = firstUrl;
    setFirstFrame((prev) => {
      if (firstUrl) {
        return prev?.url === firstUrl ? prev : { url: firstUrl, title: prev?.title || '首帧' };
      }
      if (rawFirst === null || !prev?.sourceNodeId || firstUrlChangedExternally) {
        return null;
      }
      return prev;
    });

    const rawLast = data.params?.last_frame_url;
    const lastUrl = typeof rawLast === 'string' && rawLast ? rawLast : null;
    const lastUrlChangedExternally = lastUrl !== prevParamsLastUrlRef.current;
    prevParamsLastUrlRef.current = lastUrl;
    setLastFrame((prev) => {
      if (lastUrl) {
        return prev?.url === lastUrl ? prev : { url: lastUrl, title: prev?.title || '尾帧' };
      }
      if (rawLast === null || !prev?.sourceNodeId || lastUrlChangedExternally) {
        return null;
      }
      return prev;
    });
  }, [data.params, data.model, data.output?.ratio, hasSlottedIncomingKeyframe]);

  useEffect(() => {
    if (
      !isAudioLipSyncMode &&
      hasSlottedIncomingKeyframe &&
      !isExplicitNonKeyframeVideoMode(data.params?.video_mode) &&
      videoMode !== 'first_last'
    ) {
      setVideoMode('first_last');
    }
  }, [isAudioLipSyncMode, hasSlottedIncomingKeyframe, data.params?.video_mode, videoMode]);

  useEffect(() => {
    if (!isSingleSelected || data.locked || lockedByAgent) {
      setModelMenuOpen(false);
      setSettingsMenuOpen(false);
      setAtMatch(null);
      setPinMenuOpen(false);
    }
  }, [isSingleSelected, data.locked, lockedByAgent, setAtMatch]);

  const anyMenuOpen =
    modelMenuOpen ||
    settingsMenuOpen ||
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
      setSettingsMenuOpen(false);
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
      if (insideKey !== 'settings') setSettingsMenuOpen(false);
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

  const activeRatioSpec = getVideoRatioSpec(ratio);
  const displayCardSize =
    hasVideo && naturalSize
      ? naturalSize
      : { w: activeRatioSpec.cardW, h: activeRatioSpec.cardH };
  const activeModelMeta =
    VIDEO_MODELS.find((m) => m.id === selectedModel) ?? VIDEO_MODELS[0];
  const hasUpstreamVideo = useMemo(
    () =>
      upstreamRefs.some((r) => r.modality === 'video') ||
      extractMediaUrlStrings(data.params?.reference_videos).length > 0,
    [upstreamRefs, data.params?.reference_videos],
  );
  const prevHasUpstreamVideoRef = useRef(hasUpstreamVideo);
  useEffect(() => {
    const hadUpstreamVideo = prevHasUpstreamVideoRef.current;
    prevHasUpstreamVideoRef.current = hasUpstreamVideo;
    if (hadUpstreamVideo && !hasUpstreamVideo && (videoMode === 'edit' || videoMode === 'extend')) {
      const fallbackMode: VideoMode = isKeyframeOnlyVideoModel(selectedModel)
        ? 'first_last'
        : 'reference';
      setVideoMode(fallbackMode);
      if (canEditActiveCanvas && !data.locked && !lockedByAgent) {
        const curParams = data.params ?? {};
        if (
          curParams.video_mode === 'edit' ||
          curParams.video_mode === 'extend' ||
          'omni_reference_task_type' in curParams
        ) {
          const nextParams: Record<string, unknown> = {
            ...curParams,
            video_mode: fallbackMode,
          };
          delete nextParams.omni_reference_task_type;
          runWithoutTemporalHistory(() => {
            void updateNodeData(id, { params: nextParams });
          });
        }
      }
    }
  }, [
    hasUpstreamVideo,
    videoMode,
    canEditActiveCanvas,
    data.locked,
    lockedByAgent,
    data.params,
    id,
    updateNodeData,
  ]);
  const hasAnyMediaRef = useMemo(
    () =>
      upstreamRefs.some(
        (r) => r.modality === 'image' || r.modality === 'video' || r.modality === 'audio',
      ) ||
      Boolean(
        firstFrame?.url ||
          lastFrame?.url ||
          (typeof data.params?.first_frame_url === 'string' && data.params.first_frame_url.trim()) ||
          (typeof data.params?.last_frame_url === 'string' && data.params.last_frame_url.trim()),
      ) ||
      extractMediaUrlStrings(data.params?.reference_images).length > 0 ||
      extractMediaUrlStrings(data.params?.reference_videos).length > 0 ||
      extractMediaUrlStrings(data.params?.reference_audios).length > 0,
    [
      upstreamRefs,
      firstFrame?.url,
      lastFrame?.url,
      data.params?.first_frame_url,
      data.params?.last_frame_url,
      data.params?.reference_images,
      data.params?.reference_videos,
      data.params?.reference_audios,
    ],
  );
  const canUseWebSearch = modelCaps.supportsWebSearch && !hasAnyMediaRef;
  const isDraft480p = modelCaps.supportsDraft && resolution === '480p';
  const isSeedanceModern =
    isSeedanceFlagshipModel(selectedModel) || isSeedance25FlashModel(selectedModel);
  const hasBoundKeyframe = Boolean(
    firstFrame?.url ||
      lastFrame?.url ||
      (typeof data.params?.first_frame_url === 'string' && data.params.first_frame_url.trim()) ||
      (typeof data.params?.last_frame_url === 'string' && data.params.last_frame_url.trim()),
  );
  const hasAnyVisualRef = useMemo(
    () =>
      upstreamRefs.some((r) => r.modality === 'image' || r.modality === 'video') ||
      hasBoundKeyframe ||
      extractMediaUrlStrings(data.params?.reference_images).length > 0 ||
      extractMediaUrlStrings(data.params?.reference_videos).length > 0,
    [
      upstreamRefs,
      hasBoundKeyframe,
      data.params?.reference_images,
      data.params?.reference_videos,
    ],
  );
  const isRatioLockedByMode =
    isSeedanceModern &&
    ((videoMode === 'first_last' && hasBoundKeyframe) ||
      videoMode === 'edit' ||
      videoMode === 'extend');
  const isDurationLockedByMode = isSeedanceModern && videoMode === 'edit';
  const isMultiRefOmniVideoModel =
    isSeedanceVideoModel(selectedModel) ||
    isWan30VideoModel(selectedModel) ||
    isHappyWanVideoModel(selectedModel) ||
    isKlingOmniVideoModel(selectedModel) ||
    isMiniMaxH3Model(selectedModel);
  const videoIndexBadgeModalities: readonly NodeModality[] = isMultiRefOmniVideoModel
    ? ALL_VIDEO_INDEX_BADGES
    : NO_INDEX_BADGES;
  const videoImageIndexPrefix =
    isWan30VideoModel(selectedModel) || isHappyWanVideoModel(selectedModel) ? '图' : undefined;
  const isHailuo23 =
    isMiniMaxHailuo23Model(selectedModel) || isMiniMaxHailuo23FastModel(selectedModel);
  const isHailuo23Fast = isMiniMaxHailuo23FastModel(selectedModel);
  const isHailuo23Locked1080p = isHailuo23 && resolution === '1080p';
  const isKlingStdProModel =
    isKlingVideoModel(selectedModel) && !isKling45VideoModel(selectedModel);
  const displayedRatioSpecs = useMemo(() => {
    const allowed = modelCaps.allowedRatios;
    let filtered =
      Array.isArray(allowed) && allowed.length > 0
        ? VIDEO_RATIO_SPECS.filter((sp) => allowed.includes(sp.ratio))
        : VIDEO_RATIO_SPECS;
    if (isMiniMaxH3Model(selectedModel) && !hasAnyVisualRef) {
      filtered = filtered.filter((sp) => sp.ratio !== 'adaptive');
    }
    return filtered.length > 0 ? filtered : VIDEO_RATIO_SPECS;
  }, [modelCaps.allowedRatios, selectedModel, hasAnyVisualRef]);
  const effectiveDisplayRatio: VideoRatio =
    isMiniMaxH3Model(selectedModel) && !hasAnyVisualRef && ratio === 'adaptive' ? '16:9' : ratio;
  const videoModeOptions = useMemo<{ value: VideoMode; label: string }[]>(() => {
    const base: { value: VideoMode; label: string }[] = [
      { value: 'first_last', label: isHailuo23 ? '首帧' : '首尾帧' },
    ];
    if (!isKeyframeOnlyVideoModel(selectedModel)) {
      base.push({ value: 'reference', label: '多参考' });
    }
    if (hasUpstreamVideo && modelCaps.supportsEditExtend) {
      base.push(
        { value: 'edit', label: '视频编辑' },
        { value: 'extend', label: '视频延长' },
      );
    }
    return base;
  }, [hasUpstreamVideo, isHailuo23, modelCaps.supportsEditExtend, selectedModel]);
  const resolutionOptions = useMemo(
    () =>
      modelCaps.resolutions.map((resOpt) => ({
        value: resOpt,
        label: formatVideoResolutionDisplay(resOpt),
      })),
    [modelCaps.resolutions],
  );
  const durationPresets = useMemo(
    () => getVideoDurationPresetsForModel(selectedModel, resolution),
    [selectedModel, resolution],
  );
  const hasDiscreteDurationsOnly =
    (Array.isArray(modelCaps.discreteDurations) && modelCaps.discreteDurations.length > 0) ||
    modelCaps.minDuration >= modelCaps.maxDuration;
  const totalDurationChipCount =
    (modelCaps.supportsAdaptiveDuration ? 1 : 0) + durationPresets.length;
  const activeModeLabel =
    videoMode === 'first_last'
      ? isHailuo23
        ? '首帧'
        : '首尾帧'
      : videoMode === 'edit'
        ? '视频编辑'
        : videoMode === 'extend'
          ? '视频延长'
          : '多参考';
  const activeIsDraft = Boolean(activeVerItem?.is_draft ?? data.output?.is_draft);
  const activeVendorTaskId = String(
    activeVerItem?.vendor_task_id ?? data.output?.vendor_task_id ?? '',
  ).trim();
  const activeOutputModel = activeVerItem?.model_id ?? data.output?.model_id ?? selectedModel;
  const activeDraftCreatedMs = activeVerItem?.created_at
    ? Date.parse(activeVerItem.created_at)
    : Number.NaN;
  const isDraftUpscaleExpired =
    activeIsDraft &&
    Boolean(activeVendorTaskId) &&
    Number.isFinite(activeDraftCreatedMs) &&
    Date.now() - activeDraftCreatedMs > 14 * 86_400_000;
  const isDraftUpscaleEligibleBase =
    canEditActiveCanvas &&
    !data.locked &&
    !lockedByAgent &&
    !isBusy &&
    hasVideo &&
    activeIsDraft &&
    Boolean(activeVendorTaskId) &&
    modelCaps.supportsDraft &&
    isSeedance25FlagshipModel(selectedModel) &&
    isSeedance25FlagshipModel(activeOutputModel);
  const canTwoStepDraftUpscale = isDraftUpscaleEligibleBase && !isDraftUpscaleExpired;

  useEffect(() => {
    if (status === 'done' || !activeIsDraft) {
      lastRunWasDraftUpscaleRef.current = null;
      draftUpscaleRollbackRef.current = null;
      return;
    }
    if (
      status === 'failed' &&
      lastRunWasDraftUpscaleRef.current &&
      draftUpscaleRollbackRef.current
    ) {
      const rollback = draftUpscaleRollbackRef.current;
      draftUpscaleRollbackRef.current = null;
      setResolution(rollback.resolution);
      runWithoutTemporalHistory(() => {
        void updateNodeData(id, { params: rollback.params });
      });
    }
  }, [status, activeIsDraft, id, updateNodeData]);

  // Auto-sync connected upstream image/slotted-video nodes into 首帧 / 尾帧, honoring edge.data?.slot first
  useEffect(() => {
    if (
      data.locked ||
      videoMode !== 'first_last' ||
      resolveVideoModeFromParams(data.params, hasSlottedIncomingKeyframe) !== 'first_last'
    ) {
      return;
    }
    void upstreamVideoFrameSig;
    const storeNodes = useCanvasStore.getState().nodes;

    const connectedKeyframeRefs = upstreamRefs
      .map((r) => {
        if (r.modality === 'image') {
          const frameUrl = r.url || r.thumb;
          return frameUrl ? { ...r, url: frameUrl } : null;
        }
        if (
          r.modality === 'video' &&
          (r.slot === 'first_frame' || r.slot === 'last_frame')
        ) {
          const srcNode = storeNodes.find((n) => n.id === r.nodeId);
          const lastFrameUrl =
            srcNode && srcNode.type === 'mediaNode'
              ? srcNode.data.output?.last_frame_url || ''
              : '';
          const frameUrl = lastFrameUrl || r.thumb || r.url;
          return frameUrl ? { ...r, url: frameUrl } : null;
        }
        return null;
      })
      .filter((x): x is NonNullable<typeof x> => Boolean(x));

    const connectedByNodeId = new Map(connectedKeyframeRefs.map((item) => [item.nodeId, item]));
    const allIncomingByNodeId = new Map(upstreamRefs.map((item) => [item.nodeId, item]));

    const explicitFirst = connectedKeyframeRefs.find((r) => r.slot === 'first_frame');
    const explicitLast = connectedKeyframeRefs.find((r) => r.slot === 'last_frame');

    const curFirstUrl =
      typeof data.params?.first_frame_url === 'string' && data.params.first_frame_url
        ? data.params.first_frame_url
        : null;
    const curLastUrl =
      typeof data.params?.last_frame_url === 'string' && data.params.last_frame_url
        ? data.params.last_frame_url
        : null;

    const wasFirstEdgeTracked = Boolean(
      firstFrame?.sourceNodeId || firstFrame?.edgeId || trackedFirstEdgeKeyRef.current,
    );
    const wasLastEdgeTracked = Boolean(
      lastFrame?.sourceNodeId || lastFrame?.edgeId || trackedLastEdgeKeyRef.current,
    );

    let nextFirst: FrameRefItem | null =
      firstFrame ??
      (curFirstUrl && !wasFirstEdgeTracked ? { url: curFirstUrl, title: '首帧' } : null);
    let nextLast: FrameRefItem | null =
      lastFrame ??
      (curLastUrl && !wasLastEdgeTracked ? { url: curLastUrl, title: '尾帧' } : null);

    // 1. Resolve 首帧: explicit `slot === 'first_frame'` wins, otherwise validate existing binding
    if (explicitFirst) {
      nextFirst = {
        url: explicitFirst.url,
        title: explicitFirst.title,
        sourceNodeId: explicitFirst.nodeId,
        edgeId: explicitFirst.edgeId,
      };
    } else if (nextFirst?.sourceNodeId) {
      const live = connectedByNodeId.get(nextFirst.sourceNodeId);
      const anyLive = allIncomingByNodeId.get(nextFirst.sourceNodeId);
      if (!live || (anyLive?.slot && anyLive.slot !== 'first_frame')) {
        nextFirst = null;
      } else {
        nextFirst = {
          url: live.url,
          title: live.title,
          sourceNodeId: live.nodeId,
          edgeId: live.edgeId,
        };
      }
    } else if (nextFirst) {
      const match = connectedKeyframeRefs.find(
        (img) => img.url === nextFirst!.url && (!img.slot || img.slot === 'first_frame'),
      );
      if (match) {
        nextFirst = {
          url: match.url,
          title: match.title,
          sourceNodeId: match.nodeId,
          edgeId: match.edgeId,
        };
      } else if (
        connectedKeyframeRefs.some(
          (img) => img.url === nextFirst!.url && img.slot && img.slot !== 'first_frame',
        )
      ) {
        nextFirst = null;
      }
    }

    // 2. Resolve 尾帧: explicit `slot === 'last_frame'` binds directly to lastFrame even if firstFrame is empty!
    if (isHailuo23) {
      nextLast = null;
    } else if (explicitLast) {
      nextLast = {
        url: explicitLast.url,
        title: explicitLast.title,
        sourceNodeId: explicitLast.nodeId,
        edgeId: explicitLast.edgeId,
      };
    } else if (nextLast?.sourceNodeId) {
      const live = connectedByNodeId.get(nextLast.sourceNodeId);
      const anyLive = allIncomingByNodeId.get(nextLast.sourceNodeId);
      if (
        !live ||
        (anyLive?.slot && anyLive.slot !== 'last_frame') ||
        live.nodeId === nextFirst?.sourceNodeId
      ) {
        nextLast = null;
      } else {
        nextLast = {
          url: live.url,
          title: live.title,
          sourceNodeId: live.nodeId,
          edgeId: live.edgeId,
        };
      }
    } else if (nextLast) {
      const match =
        connectedKeyframeRefs.find(
          (img) =>
            img.url === nextLast!.url &&
            (!img.slot || img.slot === 'last_frame') &&
            img.nodeId !== nextFirst?.sourceNodeId,
        ) ??
        connectedKeyframeRefs.find(
          (img) => img.url === nextLast!.url && (!img.slot || img.slot === 'last_frame'),
        );
      if (match) {
        nextLast = {
          url: match.url,
          title: match.title,
          sourceNodeId: match.nodeId,
          edgeId: match.edgeId,
        };
      } else if (
        connectedKeyframeRefs.some(
          (img) => img.url === nextLast!.url && img.slot && img.slot !== 'last_frame',
        )
      ) {
        nextLast = null;
      }
    }

    // 3. Only unslotted (!img.slot) upstream images fall back to filling empty firstFrame -> lastFrame
    const usedNodeIds = new Set<string>();
    if (nextFirst?.sourceNodeId) usedNodeIds.add(nextFirst.sourceNodeId);
    if (nextLast?.sourceNodeId) usedNodeIds.add(nextLast.sourceNodeId);
    const usedUrls = new Set<string>();
    if (nextFirst?.url) usedUrls.add(nextFirst.url);
    if (nextLast?.url) usedUrls.add(nextLast.url);

    for (const img of connectedKeyframeRefs) {
      if (img.modality !== 'image' || img.slot) continue;
      if (usedNodeIds.has(img.nodeId) || usedUrls.has(img.url)) continue;
      if (!nextFirst) {
        nextFirst = {
          url: img.url,
          title: img.title,
          sourceNodeId: img.nodeId,
          edgeId: img.edgeId,
        };
        usedNodeIds.add(img.nodeId);
        usedUrls.add(img.url);
      } else if (!nextLast && !isHailuo23) {
        nextLast = {
          url: img.url,
          title: img.title,
          sourceNodeId: img.nodeId,
          edgeId: img.edgeId,
        };
        usedNodeIds.add(img.nodeId);
        usedUrls.add(img.url);
      }
    }

    trackedFirstEdgeKeyRef.current = nextFirst?.edgeId ?? nextFirst?.sourceNodeId ?? null;
    trackedLastEdgeKeyRef.current = nextLast?.edgeId ?? nextLast?.sourceNodeId ?? null;

    if (!sameFrameRef(firstFrame, nextFirst)) {
      setFirstFrame(nextFirst);
    }
    if (!sameFrameRef(lastFrame, nextLast)) {
      setLastFrame(nextLast);
    }

    const rawNextFirstUrl = nextFirst?.url ?? null;
    const rawNextLastUrl = nextLast?.url ?? null;

    // Never auto-overwrite a non-empty external first_frame_url / last_frame_url with null
    // when there are NO incoming keyframe edges unless a previously tracked edge was disconnected!
    const nextFirstUrl =
      connectedKeyframeRefs.length === 0 &&
      rawNextFirstUrl === null &&
      curFirstUrl &&
      !wasFirstEdgeTracked
        ? curFirstUrl
        : rawNextFirstUrl;
    const nextLastUrl = isHailuo23
      ? null
      : connectedKeyframeRefs.length === 0 &&
          rawNextLastUrl === null &&
          curLastUrl &&
          !wasLastEdgeTracked
        ? curLastUrl
        : rawNextLastUrl;

    if (canMutateNode && (nextFirstUrl !== curFirstUrl || nextLastUrl !== curLastUrl)) {
      prevParamsFirstUrlRef.current = nextFirstUrl;
      prevParamsLastUrlRef.current = nextLastUrl;
      runWithoutTemporalHistory(() => {
        void updateNodeData(id, {
          params: {
            ...(data.params ?? {}),
            first_frame_url: nextFirstUrl,
            last_frame_url: nextLastUrl,
          },
        });
      });
    }
  }, [
    data.locked,
    videoMode,
    isHailuo23,
    upstreamRefs,
    upstreamVideoFrameSig,
    firstFrame,
    lastFrame,
    canMutateNode,
    data.params,
    id,
    updateNodeData,
  ]);

  const syncVideoParams = (
    patch: Partial<{
      video_mode: VideoMode;
      ratio: VideoRatio;
      resolution: VideoResolution;
      duration: number;
      generate_audio: boolean;
      output_format: 'mp4' | 'mov';
      web_search: boolean;
      first_frame_url: string | null;
      last_frame_url: string | null;
    }>,
  ) => {
    const nextMode = isAudioLipSyncMode ? 'reference' : (patch.video_mode ?? videoMode);
    const nextRes = clampVideoResolutionForModel(
      patch.resolution ?? resolution,
      selectedModel,
      modelCaps.supportsDraft ? '480p' : '720p',
    );
    const nextDur = clampVideoDurationForModel(
      patch.duration ?? duration,
      selectedModel,
      nextRes,
    );
    const rawNextRatio = clampVideoRatioForModel(patch.ratio ?? ratio, selectedModel);
    const nextRatio: VideoRatio =
      isMiniMaxH3Model(selectedModel) && !hasAnyVisualRef && rawNextRatio === 'adaptive'
        ? '16:9'
        : rawNextRatio;
    const nextOutFmt = patch.output_format ?? outputFormat;
    const nextWebSearch = patch.web_search !== undefined ? patch.web_search : webSearchOn;
    const nextFirst = isAudioLipSyncMode
      ? null
      : patch.first_frame_url !== undefined
        ? patch.first_frame_url
        : (firstFrame?.url ?? null);
    const nextLast = isAudioLipSyncMode
      ? null
      : patch.last_frame_url !== undefined
        ? patch.last_frame_url
        : (lastFrame?.url ?? null);
    prevParamsFirstUrlRef.current = nextFirst;
    prevParamsLastUrlRef.current = nextLast;
    const nextIsDraft = modelCaps.supportsDraft && nextRes === '480p';
    const nextParams: Record<string, unknown> = {
      ...(data.params ?? {}),
      video_mode: nextMode,
      resolution: nextRes,
      is_draft: nextIsDraft,
      generate_audio: modelCaps.supportsAudioGenerate
        ? (patch.generate_audio ?? audioOn)
        : false,
      first_frame_url: nextFirst,
      last_frame_url: nextLast,
    };
    if (isAudioLipSyncMode) {
      delete nextParams.ratio;
      delete nextParams.duration;
      delete nextParams.first_frame_url;
      delete nextParams.last_frame_url;
    } else {
      nextParams.ratio = nextRatio;
      nextParams.duration = nextDur;
    }
    delete nextParams.draft_task_id;
    if (isKlingStdProModel) {
      nextParams.kling_mode = nextRes === '1080p' ? 'pro' : 'std';
    } else {
      delete nextParams.kling_mode;
    }
    if (!isAudioLipSyncMode && (nextMode === 'edit' || nextMode === 'extend')) {
      nextParams.omni_reference_task_type = nextMode;
    } else {
      delete nextParams.omni_reference_task_type;
    }
    if (!isAudioLipSyncMode && modelCaps.supportsMov) {
      nextParams.output_format = nextIsDraft ? 'mp4' : nextOutFmt;
    } else {
      delete nextParams.output_format;
    }
    if (!isAudioLipSyncMode && modelCaps.supportsWebSearch && !hasAnyMediaRef && nextWebSearch) {
      nextParams.web_search = true;
    } else {
      delete nextParams.web_search;
    }
    updateNodeData(id, { params: nextParams });
  };

  const handleSetFrame = (slot: 'first' | 'last', frame: FrameRefItem | null) => {
    const otherFrame = slot === 'first' ? lastFrame : firstFrame;
    const prevFrame = slot === 'first' ? firstFrame : lastFrame;
    if (prevFrame) {
      if (
        prevFrame.edgeId &&
        prevFrame.sourceNodeId !== frame?.sourceNodeId &&
        prevFrame.sourceNodeId !== otherFrame?.sourceNodeId
      ) {
        removeEdge(prevFrame.edgeId);
      } else if (!prevFrame.edgeId && prevFrame.url !== frame?.url && prevFrame.url !== otherFrame?.url) {
        const { edges, nodes } = useCanvasStore.getState();
        for (const edge of edges) {
          if (edge.target !== id) continue;
          const src = nodes.find((n) => n.id === edge.source);
          if (
            !src ||
            src.type !== 'mediaNode' ||
            (src.data.modality !== 'image' && src.data.modality !== 'video')
          ) {
            continue;
          }
          const srcUrl =
            src.data.output?.last_frame_url ||
            src.data.output?.url ||
            src.data.output?.thumbnail_url ||
            '';
          if (srcUrl && srcUrl === prevFrame.url && src.id !== otherFrame?.sourceNodeId) {
            removeEdge(edge.id);
          }
        }
      }
    }
    if (!frame && prevFrame && otherFrame?.sourceNodeId === prevFrame.sourceNodeId && otherFrame) {
      syncIncomingEdgeSlotInStore(
        id,
        otherFrame,
        slot === 'first' ? 'last_frame' : 'first_frame',
      );
    }
    if (frame) {
      syncIncomingEdgeSlotInStore(
        id,
        frame,
        slot === 'first' ? 'first_frame' : 'last_frame',
      );
    }
    if (slot === 'first') {
      trackedFirstEdgeKeyRef.current = frame?.edgeId ?? frame?.sourceNodeId ?? null;
      setFirstFrame(frame);
      syncVideoParams({ first_frame_url: frame?.url ?? null });
    } else {
      trackedLastEdgeKeyRef.current = frame?.edgeId ?? frame?.sourceNodeId ?? null;
      setLastFrame(frame);
      syncVideoParams({ last_frame_url: frame?.url ?? null });
    }
  };

  const handleStartFramePick = (slot: 'first' | 'last') => {
    setModelMenuOpen(false);
    setSettingsMenuOpen(false);
    const curFrame = slot === 'first' ? firstFrame : lastFrame;
    startRefPickSession({
      targetNodeId: id,
      targetTitle: data.title || 'Video',
      allowedModalities: ['image'],
      initialSelectedIds: curFrame?.sourceNodeId ? [curFrame.sourceNodeId] : [],
      frameSlot: slot,
      maxSelect: 1,
      slotLabel: slot === 'first' ? '首帧' : '尾帧',
      onConfirmIds: (pickedIds) => {
        const chosenId = pickedIds[0];
        if (!chosenId) {
          handleSetFrame(slot, null);
          return;
        }
        const state = useCanvasStore.getState();
        const imgNode = state.nodes.find(
          (n): n is LumenMediaNode => n.id === chosenId && n.type === 'mediaNode',
        );
        if (!imgNode) return;
        const imgUrl = imgNode.data.output?.url || imgNode.data.output?.thumbnail_url || '';
        if (!imgUrl) return;
        const existingEdge = state.edges.find((e) => e.source === chosenId && e.target === id);
        const targetEdgeSlot = slot === 'first' ? 'first_frame' : 'last_frame';
        if (!existingEdge) {
          state.onConnect(
            {
              source: chosenId,
              target: id,
              sourceHandle: null,
              targetHandle: null,
            },
            { slot: targetEdgeSlot },
          );
        } else {
          syncIncomingEdgeSlotInStore(
            id,
            { edgeId: existingEdge.id, sourceNodeId: chosenId },
            targetEdgeSlot,
          );
        }
        const liveEdge = useCanvasStore
          .getState()
          .edges.find((e) => e.source === chosenId && e.target === id);
        handleSetFrame(slot, {
          url: imgUrl,
          title: imgNode.data.title || '图片',
          sourceNodeId: chosenId,
          edgeId: liveEdge?.id ?? existingEdge?.id,
        });
      },
    });
  };

  const handleSwapFrames = () => {
    const prevFirst = firstFrame;
    const prevLast = lastFrame;
    const edgesToPersist: { id: string; nextMeta: Record<string, unknown> }[] = [];
    runWithoutTemporalHistory(() => {
      useCanvasStore.setState((s) => ({
        edges: s.edges.map((e) => {
          if (e.target !== id) return e;
          const matchesPrevFirst = prevFirst?.edgeId
            ? e.id === prevFirst.edgeId
            : Boolean(prevFirst?.sourceNodeId && e.source === prevFirst.sourceNodeId);
          const matchesPrevLast = prevLast?.edgeId
            ? e.id === prevLast.edgeId
            : Boolean(prevLast?.sourceNodeId && e.source === prevLast.sourceNodeId);
          if (matchesPrevFirst && !matchesPrevLast) {
            const nextData: LumenEdgeData = { ...(e.data ?? {}), slot: 'last_frame' };
            edgesToPersist.push({ id: e.id, nextMeta: stripFrontendOnlyEdgeMeta(nextData) });
            return { ...e, data: nextData };
          }
          if (matchesPrevLast && !matchesPrevFirst) {
            const nextData: LumenEdgeData = { ...(e.data ?? {}), slot: 'first_frame' };
            edgesToPersist.push({ id: e.id, nextMeta: stripFrontendOnlyEdgeMeta(nextData) });
            return { ...e, data: nextData };
          }
          return e;
        }),
      }));
    });
    const { activeCanvasId, canEditActiveCanvas: canEdit } = useCanvasStore.getState();
    if (activeCanvasId && canEdit && edgesToPersist.length > 0) {
      for (const item of edgesToPersist) {
        void enqueueNodeMutation(id, () =>
          updateCanvasEdgeApi(activeCanvasId, item.id, {
            edge_meta: item.nextMeta,
          }),
        );
      }
    }
    trackedFirstEdgeKeyRef.current = prevLast?.edgeId ?? prevLast?.sourceNodeId ?? null;
    trackedLastEdgeKeyRef.current = prevFirst?.edgeId ?? prevFirst?.sourceNodeId ?? null;
    setFirstFrame(prevLast);
    setLastFrame(prevFirst);
    syncVideoParams({
      first_frame_url: prevLast?.url ?? null,
      last_frame_url: prevFirst?.url ?? null,
    });
  };

  const handleSelectRatio = (nextRatio: VideoRatio) => {
    setRatio(nextRatio);
    setNaturalSize(null);
    const spec = getVideoRatioSpec(nextRatio);
    syncVideoParams({ ratio: nextRatio });
    persistNodeSize(id, spec.cardW, spec.cardH);
  };

  const handleSelectMode = (nextMode: VideoMode) => {
    setVideoMode(nextMode);
    if (nextMode !== 'first_last') {
      const edgesToClear: { id: string; nextMeta: Record<string, unknown> }[] = [];
      runWithoutTemporalHistory(() => {
        useCanvasStore.setState((s) => ({
          edges: s.edges.map((e) => {
            if (e.target !== id) return e;
            if (e.data?.slot !== 'first_frame' && e.data?.slot !== 'last_frame') {
              return e;
            }
            const nextData: LumenEdgeData = { ...(e.data ?? {}) };
            delete nextData.slot;
            edgesToClear.push({
              id: e.id,
              nextMeta: { ...stripFrontendOnlyEdgeMeta(e.data), slot: null },
            });
            return { ...e, data: nextData };
          }),
        }));
      });
      const { activeCanvasId, canEditActiveCanvas: canEdit } = useCanvasStore.getState();
      if (activeCanvasId && canEdit && edgesToClear.length > 0) {
        for (const item of edgesToClear) {
          void enqueueNodeMutation(id, () =>
            updateCanvasEdgeApi(activeCanvasId, item.id, {
              edge_meta: item.nextMeta,
            }),
          );
        }
      }
      trackedFirstEdgeKeyRef.current = null;
      trackedLastEdgeKeyRef.current = null;
      setFirstFrame(null);
      setLastFrame(null);
      syncVideoParams({
        video_mode: nextMode,
        first_frame_url: null,
        last_frame_url: null,
      });
      return;
    }
    syncVideoParams({ video_mode: nextMode });
  };

  const handleSelectResolution = (nextRes: VideoResolution) => {
    const clampedRes = clampVideoResolutionForModel(
      nextRes,
      selectedModel,
      modelCaps.supportsDraft ? '480p' : '720p',
    );
    const clampedDur = clampVideoDurationForModel(duration, selectedModel, clampedRes);
    setResolution(clampedRes);
    if (clampedDur !== duration) {
      setDuration(clampedDur);
      if (isHailuo23 && clampedRes === '1080p') {
        showToast('1080P 仅支持 6s，时长已自动调整为 6s', 'info');
      }
    }
    syncVideoParams({ resolution: clampedRes, duration: clampedDur });
  };

  const handleSelectDuration = (nextDur: number) => {
    const clampedDur = clampVideoDurationForModel(nextDur, selectedModel, resolution);
    setDuration(clampedDur);
    syncVideoParams({ duration: clampedDur });
  };

  const handleSelectAudio = (next: boolean) => {
    setAudioOn(next);
    syncVideoParams({ generate_audio: next });
  };

  const handleSelectOutputFormat = (nextFmt: 'mp4' | 'mov') => {
    if (nextFmt === 'mov' && isDraft480p) return;
    setOutputFormat(nextFmt);
    syncVideoParams({ output_format: nextFmt });
  };

  const handleSelectWebSearch = (next: boolean) => {
    setWebSearchOn(next);
    syncVideoParams({ web_search: next });
  };

  const getEffectiveVideoRefCounts = () => {
    const imgUrls = new Set<string>();
    const vidUrls = new Set<string>();
    const audUrls = new Set<string>();
    let imgPendingCount = 0;
    let vidPendingCount = 0;
    let audPendingCount = 0;

    for (const r of upstreamRefs) {
      const isKeyframeSlot = r.slot === 'first_frame' || r.slot === 'last_frame';
      if (r.modality === 'image') {
        const u = (r.url || r.thumb || '').trim();
        if (u) imgUrls.add(u);
        else imgPendingCount += 1;
      } else if (r.modality === 'video') {
        if (isKeyframeSlot) {
          const u = (r.lastFrameUrl || r.thumb || r.url || '').trim();
          if (u) imgUrls.add(u);
          else imgPendingCount += 1;
        } else {
          const u = (r.url || '').trim();
          if (u) vidUrls.add(u);
          else vidPendingCount += 1;
        }
      } else if (r.modality === 'audio') {
        const u = (r.url || '').trim();
        if (u) audUrls.add(u);
        else audPendingCount += 1;
      }
    }

    const ffUrl = (
      firstFrame?.url ||
      (typeof data.params?.first_frame_url === 'string' ? data.params.first_frame_url : '')
    ).trim();
    if (ffUrl) imgUrls.add(ffUrl);

    const lfUrl = (
      lastFrame?.url ||
      (typeof data.params?.last_frame_url === 'string' ? data.params.last_frame_url : '')
    ).trim();
    if (lfUrl) imgUrls.add(lfUrl);

    for (const u of extractMediaUrlStrings(data.params?.reference_images)) {
      imgUrls.add(u);
    }
    for (const u of extractMediaUrlStrings(data.params?.reference_videos)) {
      vidUrls.add(u);
    }
    for (const u of extractMediaUrlStrings(data.params?.reference_audios)) {
      audUrls.add(u);
    }

    let images = imgUrls.size + imgPendingCount;
    if (images === 0 && videoMode !== 'edit' && videoMode !== 'extend') {
      const storeSnap = useCanvasStore.getState();
      const activeCards = mergeActiveCharacterCards(
        isSingleSelected ? folderCharacterCards : storeSnap.folderCharacterCards,
        isSingleSelected ? canvasCharacterCards : storeSnap.canvasCharacterCards,
      );
      const effPrompt = localPrompt.trim() || (data.prompt ?? '').trim();
      if (
        hasMatchedCharacterCardImage({
          prompt: effPrompt,
          params: data.params,
          activeCards,
        })
      ) {
        images = 1;
      }
    }

    return {
      images,
      videos: vidUrls.size + vidPendingCount,
      audios: audUrls.size + audPendingCount,
    };
  };

  const getVideoMenuSwitchBlockReason = (
    canonicalNext: string,
    refCounts: { images: number; videos: number; audios: number },
  ): string | null => {
    const refBlock = getVideoModelRefBlockReason(canonicalNext, refCounts);
    if (refBlock) return refBlock;
    const hasBoundLastFrame =
      Boolean(lastFrame?.url) ||
      Boolean(
        typeof data.params?.last_frame_url === 'string' && data.params.last_frame_url.trim(),
      ) ||
      upstreamRefs.some((r) => r.slot === 'last_frame');
    if (isMiniMaxHailuo23Model(canonicalNext) && hasBoundLastFrame) {
      return `${getShortNodeModelLabel('video', canonicalNext)} 不支持尾帧 (last_frame)，首尾帧过渡请使用 MiniMax-H3`;
    }
    return null;
  };

  const handleSelectModel = (modelId: string) => {
    const canonicalNext = resolveCanonicalNodeModel('video', modelId);
    const refCounts = getEffectiveVideoRefCounts();
    const switchBlock =
      canonicalNext === selectedModel
        ? null
        : getVideoMenuSwitchBlockReason(canonicalNext, refCounts);
    if (switchBlock) {
      showToast(`无法切换模型：${switchBlock}`, 'warning');
      return;
    }
    const curStatus = useRuntimeStore.getState().providerStatus;
    if (curStatus.loaded && !isNodeModelProviderConfigured('video', canonicalNext, curStatus)) {
      setModelMenuOpen(false);
      showToast(getMissingProviderHintForNodeModel('video', canonicalNext), 'info');
      openSettingsModal(true, 'providers');
      return;
    }
    setModelMenuOpen(false);

    const nextCaps = getVideoModelCapabilities(canonicalNext);
    const nextIsLipSync =
      isWan22S2vModel(canonicalNext) || Boolean(nextCaps.isAudioDrivenLipSync);
    const leavingLipSync = isAudioLipSyncMode && !nextIsLipSync;
    const clampedRes = clampVideoResolutionForModel(
      resolution,
      canonicalNext,
      nextCaps.supportsDraft ? '480p' : '720p',
    );
    const clampedDur = clampVideoDurationForModel(duration, canonicalNext, clampedRes);
    const rawClampedRatio = clampVideoRatioForModel(ratio, canonicalNext);
    const clampedRatio: VideoRatio =
      isMiniMaxH3Model(canonicalNext) && !hasAnyVisualRef && rawClampedRatio === 'adaptive'
        ? '16:9'
        : rawClampedRatio;
    const nextIsDraft = nextCaps.supportsDraft && clampedRes === '480p';
    const nextOutFmt: 'mp4' | 'mov' = nextCaps.supportsMov && !nextIsDraft ? outputFormat : 'mp4';
    const nextWebSearch = nextCaps.supportsWebSearch && !hasAnyMediaRef ? webSearchOn : false;
    const nextMode: VideoMode = nextIsLipSync
      ? 'reference'
      : isKeyframeOnlyVideoModel(canonicalNext)
        ? 'first_last'
        : leavingLipSync
          ? 'reference'
          : !nextCaps.supportsEditExtend && (videoMode === 'edit' || videoMode === 'extend')
            ? 'reference'
            : videoMode;

    const notices: string[] = [];
    if (clampedRes !== resolution) {
      notices.push(`清晰度已调整为 ${formatVideoResolutionDisplay(clampedRes)}`);
    }
    if (!nextIsLipSync && clampedRatio !== ratio) {
      notices.push(`画幅已调整为 ${formatVideoRatioLabel(clampedRatio)}`);
    }
    if (!nextIsLipSync && clampedDur !== duration) {
      notices.push(`时长已调整为 ${clampedDur === -1 ? '自适应' : `${clampedDur}s`}`);
    }
    if (!nextCaps.supportsDraft && Boolean(data.params?.is_draft)) {
      notices.push('已关闭样片 draft 模式');
    }
    if (nextOutFmt !== outputFormat) {
      notices.push('封装格式已切回 MP4');
    }
    if (!nextIsLipSync && nextMode !== videoMode) {
      notices.push(
        nextMode === 'first_last'
          ? isMiniMaxHailuo23Model(canonicalNext)
            ? '生成方式已切为首帧'
            : '生成方式已切为首尾帧'
          : '生成方式已切回多参考',
      );
    }

    if (nextIsLipSync && videoMode === 'first_last') {
      const edgesToClear: { id: string; nextMeta: Record<string, unknown> }[] = [];
      runWithoutTemporalHistory(() => {
        useCanvasStore.setState((s) => ({
          edges: s.edges.map((e) => {
            if (e.target !== id) return e;
            if (e.data?.slot !== 'first_frame' && e.data?.slot !== 'last_frame') {
              return e;
            }
            const nextData: LumenEdgeData = { ...(e.data ?? {}) };
            delete nextData.slot;
            edgesToClear.push({
              id: e.id,
              nextMeta: { ...stripFrontendOnlyEdgeMeta(e.data), slot: null },
            });
            return { ...e, data: nextData };
          }),
        }));
      });
      const { activeCanvasId, canEditActiveCanvas: canEdit } = useCanvasStore.getState();
      if (activeCanvasId && canEdit && edgesToClear.length > 0) {
        for (const item of edgesToClear) {
          void enqueueNodeMutation(id, () =>
            updateCanvasEdgeApi(activeCanvasId, item.id, {
              edge_meta: item.nextMeta,
            }),
          );
        }
      }
      trackedFirstEdgeKeyRef.current = null;
      trackedLastEdgeKeyRef.current = null;
      prevParamsFirstUrlRef.current = null;
      prevParamsLastUrlRef.current = null;
      setFirstFrame(null);
      setLastFrame(null);
    } else if (leavingLipSync && nextMode === 'reference') {
      const edgesToReSlot: { id: string; nextMeta: Record<string, unknown> }[] = [];
      const storeNodes = useCanvasStore.getState().nodes;
      runWithoutTemporalHistory(() => {
        useCanvasStore.setState((s) => ({
          edges: s.edges.map((e) => {
            if (e.target !== id) return e;
            if (e.data?.slot !== 'first_frame' && e.data?.slot !== 'last_frame') {
              return e;
            }
            const srcNode = storeNodes.find((n) => n.id === e.source);
            if (srcNode && srcNode.type === 'mediaNode' && srcNode.data.modality !== 'image') {
              return e;
            }
            const nextData: LumenEdgeData = { ...(e.data ?? {}), slot: 'reference' };
            edgesToReSlot.push({
              id: e.id,
              nextMeta: { ...stripFrontendOnlyEdgeMeta(e.data), slot: 'reference' },
            });
            return { ...e, data: nextData };
          }),
        }));
      });
      const { activeCanvasId, canEditActiveCanvas: canEdit } = useCanvasStore.getState();
      if (activeCanvasId && canEdit && edgesToReSlot.length > 0) {
        for (const item of edgesToReSlot) {
          void enqueueNodeMutation(id, () =>
            updateCanvasEdgeApi(activeCanvasId, item.id, {
              edge_meta: item.nextMeta,
            }),
          );
        }
      }
      trackedFirstEdgeKeyRef.current = null;
      trackedLastEdgeKeyRef.current = null;
      prevParamsFirstUrlRef.current = null;
      prevParamsLastUrlRef.current = null;
      setFirstFrame(null);
      setLastFrame(null);
    } else if (isMiniMaxHailuo23Model(canonicalNext)) {
      trackedLastEdgeKeyRef.current = null;
      prevParamsLastUrlRef.current = null;
      setLastFrame(null);
    }

    setSelectedModel(canonicalNext);
    if (clampedRes !== resolution) setResolution(clampedRes);
    if (!nextIsLipSync && clampedDur !== duration) setDuration(clampedDur);
    if (!nextIsLipSync && clampedRatio !== ratio) {
      setRatio(clampedRatio);
      setNaturalSize(null);
      const spec = getVideoRatioSpec(clampedRatio);
      persistNodeSize(id, spec.cardW, spec.cardH);
    }
    if (nextOutFmt !== outputFormat) setOutputFormat(nextOutFmt);
    if (nextWebSearch !== webSearchOn) setWebSearchOn(nextWebSearch);
    if (nextMode !== videoMode) setVideoMode(nextMode);

    const nextParams: Record<string, unknown> = {
      ...(data.params ?? {}),
      video_mode: nextMode,
      resolution: clampedRes,
      is_draft: nextIsDraft,
      generate_audio: nextCaps.supportsAudioGenerate ? audioOn : false,
    };
    if (nextIsLipSync) {
      delete nextParams.ratio;
      delete nextParams.duration;
      delete nextParams.first_frame_url;
      delete nextParams.last_frame_url;
    } else {
      nextParams.ratio = clampedRatio;
      nextParams.duration = clampedDur;
      if (leavingLipSync && nextMode === 'reference') {
        delete nextParams.first_frame_url;
        delete nextParams.last_frame_url;
      } else if (isMiniMaxHailuo23Model(canonicalNext)) {
        delete nextParams.last_frame_url;
      }
    }
    if (isKlingVideoModel(canonicalNext) && !isKling45VideoModel(canonicalNext)) {
      nextParams.kling_mode = clampedRes === '1080p' ? 'pro' : 'std';
    } else {
      delete nextParams.kling_mode;
    }
    if (!nextCaps.supportsDraft) {
      delete nextParams.draft_task_id;
    }
    if (!nextIsLipSync && nextCaps.supportsMov) {
      nextParams.output_format = nextOutFmt;
    } else {
      delete nextParams.output_format;
    }
    if (!nextIsLipSync && nextWebSearch) {
      nextParams.web_search = true;
    } else {
      delete nextParams.web_search;
    }
    if (!nextIsLipSync && (nextMode === 'edit' || nextMode === 'extend')) {
      nextParams.omni_reference_task_type = nextMode;
    } else {
      delete nextParams.omni_reference_task_type;
    }

    updateNodeData(id, {
      model: canonicalNext,
      params: nextParams,
    });
    if (notices.length > 0) {
      const targetMeta = VIDEO_MODELS.find((m) => m.id === canonicalNext);
      showToast(`已切换至 ${targetMeta?.label ?? canonicalNext}：${notices.join('，')}`, 'info');
    }
  };

  const handleTogglePinColor = (c: Exclude<PinColor, null>) => {
    const next = pinColors.includes(c)
      ? pinColors.filter((x) => x !== c)
      : [...pinColors, c];
    updateNodeData(id, { pinColors: next });
  };

  const handleUploadVideoFile = async (file: File | undefined) => {
    if (!file || !canEditActiveCanvas || data.locked || lockedByAgent || isBusy) return;
    if (hasTimelineSpec) {
      showToast('时间轴工程节点请在分镜剪辑台中编辑素材', 'info');
      return;
    }
    const check = validateMediaUploadFile(file);
    if (!check.ok || check.modality !== 'video') {
      setComposerBanner({ kind: 'error', text: check.error || '请上传常见视频格式 (MP4/MOV/WEBM)' });
      return;
    }
    const originCanvasId = useCanvasStore.getState().activeCanvasId;
    try {
      setNodeRuntime(id, { status: 'generating', progress: 40, message: '上传视频中...' });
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
        mimeType: file.type || 'video/mp4',
        prompt: `本地上传: ${file.name}`,
      });
      const firstVer = uploadedPatch.versions[0];
      const newVerItem = {
        ...firstVer,
        version: nextVer,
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
          data.title && data.title !== 'Video' && data.title !== '视频'
            ? data.title
            : file.name.slice(0, 32),
        ...(!hasPriorGeneratedVersions ? { model: undefined } : {}),
        params: nextParams,
        output: {
          ...curOutput,
          ...uploadedPatch,
          is_draft: false,
          active_version: nextVer,
          active_version_id: null,
          versions: [...curVersions, newVerItem],
          versions_count: Math.max(prevCount, curVersions.length) + 1,
          versions_max_version: nextVer,
        } as MediaNodeData['output'],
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
    if (check.modality !== 'video') return;
    e.preventDefault();
    e.stopPropagation();
    if (hasTimelineSpec) {
      showToast('时间轴工程节点请在分镜剪辑台中编辑素材', 'info');
      return;
    }
    await handleUploadVideoFile(file);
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
    const targetUrl = videoUrl || previewSrc;
    if (!targetUrl) return;
    const mime = (data.output?.mime_type || '').toLowerCase();
    const ext = mime.includes('webm')
      ? 'webm'
      : mime.includes('quicktime') || /\.mov(\?|$)/i.test(targetUrl)
        ? 'mov'
        : 'mp4';
    const baseName = `${data.title || 'video'}_v${activeVersion || 1}`.replace(
      /[\\/:*?"<>|]+/g,
      '_',
    );
    const filename = baseName.toLowerCase().endsWith(`.${ext}`) ? baseName : `${baseName}.${ext}`;
    void downloadMediaFile(targetUrl, filename, {
      assetId: data.output?.asset_id,
      nodeId: id,
    }).catch((err) => {
      showToast(err instanceof Error ? err.message : '下载视频失败', 'warning');
    });
  };

  const handleExtractAudio = async () => {
    if (!canEditActiveCanvas || lockedByAgent || isBusy || extractingAudio || !hasVideo) return;
    setCtxMenuPos(null);
    const originCanvasId = useCanvasStore.getState().activeCanvasId;
    setExtractingAudio(true);
    try {
      const res = await clipVideoNodeApi(id, {
        mode: 'extract_audio',
        output_format: 'wav',
        save_to_canvas: true,
      });
      if (originCanvasId && useCanvasStore.getState().activeCanvasId !== originCanvasId) return;
      if (originCanvasId) {
        try {
          const detail = await fetchCanvasDetail(originCanvasId);
          if (useCanvasStore.getState().activeCanvasId === originCanvasId) {
            useCanvasStore
              .getState()
              .upsertServerNodesAndEdges(
                (detail.nodes ?? []) as unknown as Record<string, unknown>[],
                (detail.edges ?? []) as unknown as Record<string, unknown>[],
              );
          }
        } catch {
          // SSE canvas.patch will also deliver the extracted audio node
        }
      }
      const fromItems = (res.items ?? [])
        .map((it) => it.node_id)
        .filter((nid): nid is string => Boolean(nid));
      const createdNodeIds =
        fromItems.length > 0 ? fromItems : res.node_id ? [res.node_id] : [];
      for (const nid of createdNodeIds) {
        setNodeRuntime(nid, {
          status: 'done',
          progress: 100,
          lockedByAgent: false,
          message: '',
        });
      }
      if (createdNodeIds.length > 0) {
        const idSet = new Set(createdNodeIds);
        runWithoutTemporalHistory(() => {
          useCanvasStore.setState((s) => ({
            nodes: s.nodes.map((n) => ({ ...n, selected: idSet.has(n.id) })),
          }));
        });
        useRuntimeStore.getState().pulseFlashingNodes(createdNodeIds);
        pulseHighlightNode(createdNodeIds[0]);
        requestViewportFocus({ nodeIds: createdNodeIds, highlight: true, ts: Date.now() });
      }
      const msg = '零模型消耗 · 已提取音轨为音频节点 (WAV)，可直接连入声音复刻';
      showToast(msg, 'success');
      setComposerBanner({ kind: 'delivered', agentText: msg });
    } catch (err) {
      if (originCanvasId && useCanvasStore.getState().activeCanvasId !== originCanvasId) return;
      const msg = err instanceof Error ? err.message : '提取音轨失败';
      showToast(msg, 'warning');
      setComposerBanner({ kind: 'error', text: msg });
    } finally {
      setExtractingAudio(false);
    }
  };

  const handleCancelNodeGeneration = async () => {
    if (cancellingGen || !canEditActiveCanvas) return;
    const canvasId = useCanvasStore.getState().activeCanvasId;
    if (!canvasId) return;
    setCtxMenuPos(null);
    setCancellingGen(true);
    try {
      const res = await cancelNodeGenerationApi(canvasId, id);
      const nextStatus = (res.node_status as NodeStatus | undefined) || (hasVideo ? 'done' : 'idle');
      setNodeRuntime(id, {
        status: nextStatus,
        progress: nextStatus === 'done' ? 100 : 0,
        lockedByAgent: false,
        gracefulLanding: false,
        startedAt: undefined,
        stage: undefined,
        message: '',
      });
      showToast('已放弃本次等待并释放生成槽位', 'info');
    } catch (err) {
      showToast(err instanceof Error ? err.message : '放弃等待失败', 'warning');
    } finally {
      setCancellingGen(false);
    }
  };

  const handleDraftUpscale = async (targetRes: '1080p' | '4k' = '1080p') => {
    if (!canTwoStepDraftUpscale || !activeVendorTaskId) return;
    const curStatus = useRuntimeStore.getState().providerStatus;
    if (curStatus.loaded && !isNodeModelProviderConfigured('video', selectedModel, curStatus)) {
      showToast(getMissingProviderHintForNodeModel('video', selectedModel), 'info');
      openSettingsModal(true, 'providers');
      return;
    }
    stopDictation({ discardPending: true });
    const targetLabel = targetRes === '4k' ? '4K' : '1080p';
    const trimmedPrompt = localPrompt.trim() || (data.prompt ?? '').trim();
    const promptToRun = trimmedPrompt || data.title || 'Video';
    const prevResolution = resolution;
    const prevParams: Record<string, unknown> = { ...(data.params ?? {}) };
    const persistedParams: Record<string, unknown> = {
      ...prevParams,
      resolution: targetRes,
      is_draft: false,
      is_uploaded: false,
    };
    delete persistedParams.draft_task_id;
    const upscaleRequestParams: Record<string, unknown> = {
      ...persistedParams,
      draft_task_id: activeVendorTaskId,
    };
    draftUpscaleRollbackRef.current = {
      resolution: prevResolution,
      params: prevParams,
    };
    lastRunWasDraftUpscaleRef.current = targetRes;
    setNodeRuntime(id, {
      status: 'generating',
      progress: 15,
      message: `正在基于样片升清至 ${targetLabel} 正式版...`,
    });
    try {
      promptDirtyRef.current = false;
      setResolution(targetRes);
      await updateNodeData(id, {
        executionMode: 'manual',
        ...(trimmedPrompt ? { prompt: trimmedPrompt } : {}),
        model: selectedModel,
        params: persistedParams,
      });
      await executeNodeDirect(id, promptToRun, selectedModel, upscaleRequestParams);
      setComposerBanner({
        kind: 'delivered',
        agentText: `已提交 Seedance 2.5 两步法样片升清任务（${targetLabel} 正式版）`,
      });
    } catch (err) {
      const msg = err instanceof Error ? err.message : '样片升清失败';
      const rollback = draftUpscaleRollbackRef.current;
      draftUpscaleRollbackRef.current = null;
      setResolution(rollback?.resolution ?? prevResolution);
      runWithoutTemporalHistory(() => {
        void updateNodeData(id, { params: rollback?.params ?? prevParams });
      });
      setNodeRuntime(id, { status: 'failed', progress: 0, message: msg });
      setComposerBanner({ kind: 'error', text: msg });
    }
  };

  const handlePromoteDraftTo1080p = () => {
    const curStatus = useRuntimeStore.getState().providerStatus;
    if (curStatus.loaded && !isNodeModelProviderConfigured('video', selectedModel, curStatus)) {
      showToast(getMissingProviderHintForNodeModel('video', selectedModel), 'info');
      openSettingsModal(true, 'providers');
      return;
    }
    stopDictation({ discardPending: true });
    const prompt = localPrompt.trim() || data.prompt || data.title;
    const newId = branchDownstreamNode(id, 'video');
    if (!newId) return;
    const effFirst =
      firstFrame?.url ||
      (typeof data.params?.first_frame_url === 'string' ? data.params.first_frame_url : '');
    const effLast =
      lastFrame?.url ||
      (typeof data.params?.last_frame_url === 'string' ? data.params.last_frame_url : '');
    const hdParams: Record<string, unknown> = {
      ...(data.params ?? {}),
      video_mode: videoMode,
      ratio,
      resolution: '1080p',
      is_draft: false,
      duration,
      generate_audio: audioOn,
      ...(videoMode === 'first_last'
        ? {
            ...(effFirst ? { first_frame_url: effFirst } : {}),
            ...(effLast ? { last_frame_url: effLast } : {}),
          }
        : {}),
    };
    delete hdParams.draft_task_id;
    delete hdParams.seed;
    setNodeRuntime(newId, {
      status: 'generating',
      progress: 15,
      message: '正在合成 1080P 正式片...',
    });
    setComposerBanner({
      kind: 'delivered',
      agentText: '正在原样片右侧生成相连的 1080P 正式片视频节点',
    });
    void Promise.resolve(
      updateNodeData(newId, {
        title: `${data.title || 'Video'} · 正式片 1080P`,
        executionMode: 'manual',
        prompt,
        model: selectedModel,
        params: hdParams,
      }),
    )
      .then(() => executeNodeDirect(newId, prompt, selectedModel, hdParams))
      .catch((err) => {
        const msg = err instanceof Error ? err.message : '生成失败';
        setNodeRuntime(newId, { status: 'failed', progress: 0, message: msg });
        setComposerBanner({ kind: 'error', text: msg });
      });
  };

  const handleRunGenerate = async (overrideResolution?: VideoResolution) => {
    if (!canEditActiveCanvas || data.locked || lockedByAgent || isBusy) return;
    stopDictation({ discardPending: true });
    const requiresPrompt = modelCaps.requiresPrompt !== false && !isAudioLipSyncMode;
    const promptToRun = isAudioLipSyncMode
      ? ''
      : localPrompt.trim() || (data.prompt ?? '').trim();
    if (requiresPrompt && !promptToRun) return;

    const curStatus = useRuntimeStore.getState().providerStatus;
    if (curStatus.loaded && !isNodeModelProviderConfigured('video', selectedModel, curStatus)) {
      showToast(getMissingProviderHintForNodeModel('video', selectedModel), 'info');
      openSettingsModal(true, 'providers');
      return;
    }

    const refCounts = getEffectiveVideoRefCounts();
    if (isAudioLipSyncMode && (refCounts.images < 1 || refCounts.audios < 1)) {
      showToast('万相 Wan 2.2 数字人口型需连入 1 张人像图 + 1 段人声音频（≤20s）', 'warning');
      return;
    }
    if (isMiniMaxHailuo23FastModel(selectedModel) && refCounts.images < 1) {
      showToast(
        'Hailuo 2.3 Fast 仅支持首帧图生视频，请先连入 1 张首帧图片（纯文生视频请使用 Hailuo 2.3 标准版或 MiniMax-H3）',
        'warning',
      );
      return;
    }
    const refBlock = getVideoModelRefBlockReason(selectedModel, refCounts);
    if (refBlock) {
      showToast(refBlock, 'warning');
      return;
    }

    const effectiveRes = clampVideoResolutionForModel(
      overrideResolution ?? resolution,
      selectedModel,
      modelCaps.supportsDraft ? '480p' : '720p',
    );
    const effectiveIsDraft = modelCaps.supportsDraft && effectiveRes === '480p';
    const effectiveDur = clampVideoDurationForModel(duration, selectedModel, effectiveRes);
    const rawClampedRatio = clampVideoRatioForModel(ratio, selectedModel);
    const effectiveRatio: VideoRatio =
      isMiniMaxH3Model(selectedModel) && !hasAnyVisualRef && rawClampedRatio === 'adaptive'
        ? '16:9'
        : rawClampedRatio;
    const cleanParams: Record<string, unknown> = {
      ...(data.params ?? {}),
      video_mode: isAudioLipSyncMode ? 'reference' : videoMode,
      resolution: effectiveRes,
      is_draft: effectiveIsDraft,
      generate_audio: modelCaps.supportsAudioGenerate ? audioOn : false,
      is_uploaded: false,
    };
    if (isAudioLipSyncMode) {
      delete cleanParams.ratio;
      delete cleanParams.duration;
      delete cleanParams.first_frame_url;
      delete cleanParams.last_frame_url;
      delete cleanParams.omni_reference_task_type;
      delete cleanParams.output_format;
      delete cleanParams.web_search;
      delete cleanParams.kling_mode;
    } else {
      cleanParams.ratio = effectiveRatio;
      cleanParams.duration = effectiveDur;
      if (isKlingStdProModel) {
        cleanParams.kling_mode = effectiveRes === '1080p' ? 'pro' : 'std';
      } else {
        delete cleanParams.kling_mode;
      }
      if (videoMode === 'first_last') {
        if (firstFrame?.url) cleanParams.first_frame_url = firstFrame.url;
        else delete cleanParams.first_frame_url;
        if (!isHailuo23 && lastFrame?.url) cleanParams.last_frame_url = lastFrame.url;
        else delete cleanParams.last_frame_url;
      } else {
        delete cleanParams.first_frame_url;
        delete cleanParams.last_frame_url;
      }
      if (videoMode === 'edit' || videoMode === 'extend') {
        cleanParams.omni_reference_task_type = videoMode;
      } else {
        delete cleanParams.omni_reference_task_type;
      }
      if (modelCaps.supportsMov) {
        cleanParams.output_format = effectiveIsDraft ? 'mp4' : outputFormat;
      } else {
        delete cleanParams.output_format;
      }
      if (canUseWebSearch && webSearchOn) {
        cleanParams.web_search = true;
      } else {
        delete cleanParams.web_search;
      }
    }
    delete cleanParams.draft_task_id;
    lastRunWasDraftUpscaleRef.current = null;
    draftUpscaleRollbackRef.current = null;
    setNodeRuntime(id, {
      status: 'generating',
      progress: 15,
      message: t.canvas.directGenerating,
    });
    try {
      promptDirtyRef.current = false;
      await updateNodeData(id, {
        executionMode: 'manual',
        ...(isAudioLipSyncMode ? {} : { prompt: promptToRun }),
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
    if (isAudioLipSyncMode || modelCaps.requiresPrompt === false) return;
    const raw = localPrompt.trim() || (data.prompt ?? '').trim();
    if (!raw || isBusy || polishing || !canMutateNode) return;
    const curStatus = useRuntimeStore.getState().providerStatus;
    if (curStatus.loaded && !isNodeModelProviderConfigured('video', selectedModel, curStatus)) {
      showToast(getMissingProviderHintForNodeModel('video', selectedModel), 'info');
      openSettingsModal(true, 'providers');
      return;
    }
    setPolishing(true);
    try {
      const res = await polishNodePromptApi(
        id,
        raw,
        'video',
        {
          ratio,
          resolution,
          duration,
          video_mode: videoMode,
          ...(videoMode === 'edit' || videoMode === 'extend'
            ? { omni_reference_task_type: videoMode }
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

  const handleContinueFromLastFrame = async () => {
    if (!canEditActiveCanvas || isBusy || continuingLastFrame) return;
    setCtxMenuPos(null);
    const originCanvasId = useCanvasStore.getState().activeCanvasId;
    setContinuingLastFrame(true);
    try {
      const safeFallbackImg = hasRealPoster ? rawPosterUrl : (!isRealVideo ? previewSrc : '');
      let resolvedFrameUrl = data.output?.last_frame_url || '';
      if (!resolvedFrameUrl && isRealVideo && videoUrl) {
        showToast('正在提取本段尾帧...', 'info');
        try {
          const frameFile = await captureVideoFrameToFile(
            videoUrl,
            'last',
            `${id}_last_frame.png`,
            null,
            { canvasId: originCanvasId, nodeId: id },
          );
          if (originCanvasId && useCanvasStore.getState().activeCanvasId !== originCanvasId) return;
          const uploaded = await uploadAssetFile(frameFile, resolveActiveCanvasUploadSpace());
          if (originCanvasId && useCanvasStore.getState().activeCanvasId !== originCanvasId) return;
          resolvedFrameUrl = uploaded.url;
        } catch {
          if (originCanvasId && useCanvasStore.getState().activeCanvasId !== originCanvasId) return;
          resolvedFrameUrl = safeFallbackImg;
        }
      }
      if (originCanvasId && useCanvasStore.getState().activeCanvasId !== originCanvasId) return;
      if (!resolvedFrameUrl) {
        resolvedFrameUrl = safeFallbackImg;
      }
      if (!resolvedFrameUrl) {
        showToast('未能获取当前视频尾帧画面', 'warning');
        return;
      }

      if (!data.output?.last_frame_url && resolvedFrameUrl && resolvedFrameUrl !== videoUrl) {
        void updateNodeData(id, {
          output: {
            ...data.output,
            last_frame_url: resolvedFrameUrl,
          },
        });
      }

      const newId = branchDownstreamNode(id, 'video', { slot: 'first_frame' });
      if (!newId) return;
      await updateNodeData(newId, {
        title: `${data.title || '视频'} · 续镜`,
        executionMode: 'manual',
        model: selectedModel,
        prompt: '',
        params: {
          video_mode: 'first_last',
          first_frame_url: resolvedFrameUrl,
          last_frame_url: null,
          ratio,
          resolution,
          is_draft: modelCaps.supportsDraft && resolution === '480p',
          duration,
          generate_audio: audioOn,
        },
      });
      if (originCanvasId && useCanvasStore.getState().activeCanvasId !== originCanvasId) return;

      runWithoutTemporalHistory(() => {
        useCanvasStore.setState((s) => ({
          nodes: s.nodes.map((n) => ({ ...n, selected: n.id === newId })),
        }));
      });
      pulseHighlightNode(newId);
      requestViewportFocus({ nodeIds: [newId], highlight: true, ts: Date.now() });
      const msg = '已提取本段尾帧作为新镜头首帧，输入下一镜动作即可续拍';
      showToast(msg, 'success');
      setComposerBanner({ kind: 'delivered', agentText: msg });
    } catch (err) {
      if (originCanvasId && useCanvasStore.getState().activeCanvasId !== originCanvasId) return;
      showToast(err instanceof Error ? err.message : '提取尾帧续拍失败', 'warning');
    } finally {
      setContinuingLastFrame(false);
    }
  };

  const ctxMenuPortal = ctxMenuPos ? (
    <NodeContextMenuPortal
      nodeId={id}
      ctxMenuRef={ctxMenuRef}
      ctxMenuPos={ctxMenuPos}
      onClose={() => setCtxMenuPos(null)}
      hasContent={hasVideo}
      locked={data.locked}
      lockedByAgent={lockedByAgent}
      onSaveAsset={() => void handleSaveAsset()}
      maxBottomReserve={hasVideo ? 520 : 280}
      alwaysTopActions={
        hasTimelineSpec || (canEditActiveCanvas && (isBusy || runtime?.gracefulLanding)) ? (
          <>
            {canEditActiveCanvas && (isBusy || runtime?.gracefulLanding) && (
              <button
                type="button"
                disabled={cancellingGen}
                onClick={() => void handleCancelNodeGeneration()}
                className="flex w-full items-center gap-2.5 rounded-[8px] px-3 py-2 text-left font-medium text-danger transition-colors duration-100 hover:bg-danger/12 disabled:opacity-40 cursor-pointer"
              >
                {cancellingGen ? (
                  <Loader2 className="h-4 w-4 shrink-0 animate-spin text-danger" strokeWidth={1.75} />
                ) : (
                  <X className="h-4 w-4 shrink-0 text-danger" strokeWidth={1.75} />
                )}
                <span>强制放弃等待</span>
              </button>
            )}
            {hasTimelineSpec && (
              <button
                type="button"
                disabled={lockedByAgent}
                onClick={() => {
                  setCtxMenuPos(null);
                  openStoryboardPlayer({ timelineNodeId: id });
                }}
                className="flex w-full items-center justify-between gap-2.5 rounded-[8px] px-3 py-2 text-left font-medium text-accent transition-colors duration-100 hover:bg-accent-soft/65 disabled:opacity-40 cursor-pointer"
              >
                <span className="flex items-center gap-2.5">
                  <Clapperboard className="h-4 w-4 shrink-0 text-accent" strokeWidth={1.75} />
                  <span>时间轴精修</span>
                </span>
                {timelineRevision > 0 && (
                  <span className="font-mono text-[11px] font-normal text-fg-faint tabular-nums">
                    r{timelineRevision}
                  </span>
                )}
              </button>
            )}
          </>
        ) : undefined
      }
      customContentActions={
        canEditActiveCanvas ? (
          <>
            <button
              type="button"
              disabled={continuingLastFrame || isBusy}
              onClick={() => void handleContinueFromLastFrame()}
              className="flex w-full items-center gap-2.5 rounded-[8px] px-3 py-2 text-left font-medium transition-colors duration-100 hover:bg-control disabled:opacity-40 cursor-pointer"
            >
              {continuingLastFrame ? (
                <Loader2 className="h-4 w-4 shrink-0 animate-spin text-fg-muted" strokeWidth={1.75} />
              ) : (
                <StepForward className="h-4 w-4 shrink-0 text-fg-muted" strokeWidth={1.75} />
              )}
              <span>以尾帧续拍下一镜</span>
            </button>
            <button
              type="button"
              disabled={lockedByAgent || isBusy}
              onClick={() => {
                setCtxMenuPos(null);
                openVideoStudio(id, 'breakdown');
              }}
              className="flex w-full items-center gap-2.5 rounded-[8px] px-3 py-2 text-left font-medium transition-colors duration-100 hover:bg-control disabled:opacity-40 cursor-pointer"
            >
              <Clapperboard className="h-4 w-4 shrink-0 text-accent" strokeWidth={1.75} />
              <span>分镜拉片与一键复刻</span>
            </button>
            <button
              type="button"
              disabled={lockedByAgent}
              onClick={() => {
                setCtxMenuPos(null);
                openVideoStudio(id, 'trim');
              }}
              className="flex w-full items-center gap-2.5 rounded-[8px] px-3 py-2 text-left font-medium transition-colors duration-100 hover:bg-control disabled:opacity-40 cursor-pointer"
            >
              <Scissors className="h-4 w-4 shrink-0 text-fg-muted" strokeWidth={1.75} />
              <span>无损修剪与提取帧</span>
            </button>
            <button
              type="button"
              disabled={lockedByAgent || isBusy || extractingAudio}
              onClick={() => void handleExtractAudio()}
              className="flex w-full items-center gap-2.5 rounded-[8px] px-3 py-2 text-left font-medium transition-colors duration-100 hover:bg-control disabled:opacity-40 cursor-pointer"
            >
              {extractingAudio ? (
                <Loader2 className="h-4 w-4 shrink-0 animate-spin text-fg-muted" strokeWidth={1.75} />
              ) : (
                <AudioLines className="h-4 w-4 shrink-0 text-fg-muted" strokeWidth={1.75} />
              )}
              <span>提取音轨为音频节点</span>
            </button>
            <button
              type="button"
              disabled={lockedByAgent}
              onClick={() => {
                setCtxMenuPos(null);
                openVideoStudio(id, 'trim');
              }}
              className="flex w-full items-center gap-2.5 rounded-[8px] px-3 py-2 text-left font-medium transition-colors duration-100 hover:bg-control disabled:opacity-40 cursor-pointer"
            >
              <Captions className="h-4 w-4 shrink-0 text-fg-muted" strokeWidth={1.75} />
              <span>字幕烧录</span>
            </button>
            <button
              type="button"
              disabled={lockedByAgent}
              onClick={() => {
                setCtxMenuPos(null);
                openVideoStudio(id, 'retake');
              }}
              className="flex w-full items-center gap-2.5 rounded-[8px] px-3 py-2 text-left font-medium transition-colors duration-100 hover:bg-control disabled:opacity-40 cursor-pointer"
            >
              <Camera className="h-4 w-4 shrink-0 text-fg-muted" strokeWidth={1.75} />
              <span>重拍与前后延长</span>
            </button>
            <button
              type="button"
              disabled={lockedByAgent}
              onClick={() => {
                setCtxMenuPos(null);
                openVideoStudio(id, 'replace');
              }}
              className="flex w-full items-center gap-2.5 rounded-[8px] px-3 py-2 text-left font-medium transition-colors duration-100 hover:bg-control disabled:opacity-40 cursor-pointer"
            >
              <Wand2 className="h-4 w-4 shrink-0 text-fg-muted" strokeWidth={1.75} />
              <span>视频替换与移除</span>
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
    const lodThumb = effectivePosterUrl;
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
        className={`lumen-node-card relative flex flex-col items-center justify-center rounded-[12px] border border-line bg-panel shadow-lm-sm ${
          refPick.isIneligible ? 'opacity-30 grayscale-[35%]' : ''
        }`}
      >
        <NodeFlowHandles />
        <NodeRefPickOverlay state={refPick} />
        <NodeLowDetailHeader
          Icon={Video}
          modality="video"
          title={data.title}
          defaultTitle="Video"
        />
        {lodThumb ? (
          <img
            src={lodThumb}
            alt={data.title || 'Video'}
            loading="lazy"
            decoding="async"
            draggable={false}
            className="h-full w-full rounded-[11px] object-cover select-none"
          />
        ) : hasTimelineSpec ? (
          <Clapperboard className="h-6 w-6 text-accent" strokeWidth={1.75} />
        ) : (
          <Video className="h-6 w-6 text-fg-faint" strokeWidth={1.75} />
        )}
        {ctxMenuPortal}
      </div>
    );
  }

  const plannedVideoPromptText = (localPrompt || data.prompt || '').trim();
  const rawVideoDataRec = data as unknown as Record<string, unknown>;
  const rawVideoCfgRec =
    rawVideoDataRec.config && typeof rawVideoDataRec.config === 'object'
      ? (rawVideoDataRec.config as Record<string, unknown>)
      : null;
  const videoSkipReason = String(
    runtime?.lastSkipReason ??
      rawVideoCfgRec?.last_skip_reason ??
      rawVideoDataRec.last_skip_reason ??
      data.params?.last_skip_reason ??
      '',
  ).trim();
  const videoSkipReasonTip =
    videoSkipReason === 'cancelled'
      ? '该节点上次生成已手动放弃，随时可点击重新生成'
      : videoSkipReason === 'skipped'
        ? '该节点在确认卡片中已跳过，随时可点击生成'
        : videoSkipReason || undefined;
  const isVideoExplicitSkipped =
    Boolean(videoSkipReason) ||
    (runtime?.status as string) === 'skipped' ||
    Boolean(runtime?.message && runtime.message.includes('跳过'));
  const isPlannedOrSkippedEmptyVideo =
    !hasVideo &&
    !hasTimelineSpec &&
    !isBusy &&
    Boolean(plannedVideoPromptText) &&
    (isVideoExplicitSkipped ||
      data.executionMode !== 'manual' ||
      Boolean(data.agentName) ||
      Boolean(data.params?.planned_by_agent));

  const realOutputResolution =
    (typeof data.output?.resolution === 'string' && data.output.resolution.trim()) ||
    probedResolution ||
    '';
  const completedOutputDuration = Number(data.output?.duration) || videoDuration || 0;
  const realDurationLabel =
    completedOutputDuration > 0 ? `${Math.max(1, Math.round(completedOutputDuration))}s` : '';
  const videoCornerBadgeText = isUploadedVideo
    ? realOutputResolution && realDurationLabel
      ? `${realOutputResolution} · ${realDurationLabel}`
      : realDurationLabel
        ? `本地视频 · ${realDurationLabel}`
        : realOutputResolution
          ? `本地视频 · ${realOutputResolution}`
          : '本地视频'
    : `${realOutputResolution ? formatVideoResolutionDisplay(realOutputResolution) : formatVideoResolutionDisplay(resolution)} · ${
        realDurationLabel ||
        (isAudioLipSyncMode
          ? '口型直驱'
          : duration === -1
            ? '自适应'
            : `${Math.max(1, Math.round(duration))}s`)
      }`;

  const rawStageText = String(runtimeMeta?.stage || activeTaskMeta?.stage || '').toLowerCase();
  const isGracefulLandingBusy =
    (status === 'generating' || status === 'queued') && Boolean(runtime?.gracefulLanding);
  const busyStageLabel = isGracefulLandingBusy
    ? '收尾落盘中'
    : runtime?.message?.includes('上传')
      ? '上传中'
      : status === 'queued' ||
          rawStageText.includes('queue') ||
          rawStageText.includes('排队') ||
          runtime?.message?.includes('排队') ||
          (progress <= 25 &&
            (activeNodeTask?.status === 'pending' || activeNodeTask?.status === 'ready'))
        ? '排队中'
        : '渲染中';
  const busyModelLabel = activeModelMeta?.label || '视频生成';
  const busyElapsedLabel = formatBusyElapsed(busyElapsedSec);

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
        accept="video/*"
        className="hidden"
        onChange={(e) => {
          const f = e.target.files?.[0];
          e.target.value = '';
          void handleUploadVideoFile(f);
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
          {hasTimelineSpec && (
            <>
              <button
                type="button"
                onClick={(e) => {
                  e.stopPropagation();
                  openStoryboardPlayer({ timelineNodeId: id });
                }}
                title="打开多轨分镜剪辑台精修此成片工程"
                className="inline-flex h-7 items-center gap-1 rounded-[7px] bg-accent-soft px-2.5 text-[11px] font-semibold text-accent transition-colors hover:bg-accent hover:text-accent-fg cursor-pointer"
              >
                <Clapperboard className="h-3.5 w-3.5" strokeWidth={1.75} />
                <span>时间轴精修</span>
              </button>
              {(hasVideo || (canEditActiveCanvas && !lockedByAgent)) && (
                <span className="mx-0.5 h-4 w-px bg-line" />
              )}
            </>
          )}

          {canEditActiveCanvas && hasVideo && (
            <>
              <TopBarIconBtn
                label="以尾帧续拍下一镜"
                active={continuingLastFrame}
                onClick={() => void handleContinueFromLastFrame()}
              >
                {continuingLastFrame ? (
                  <Loader2 className="h-3.5 w-3.5 animate-spin" strokeWidth={1.75} />
                ) : (
                  <StepForward className="h-3.5 w-3.5" strokeWidth={1.75} />
                )}
              </TopBarIconBtn>

              {!lockedByAgent && (
                <>
                  <TopBarIconBtn
                    label="分镜拉片"
                    onClick={() => openVideoStudio(id, 'breakdown')}
                  >
                    <Clapperboard className="h-3.5 w-3.5" strokeWidth={1.75} />
                  </TopBarIconBtn>

                  <TopBarIconBtn label="无损修剪" onClick={() => openVideoStudio(id, 'trim')}>
                    <Scissors className="h-3.5 w-3.5" strokeWidth={1.75} />
                  </TopBarIconBtn>

                  <TopBarIconBtn label="提取帧" onClick={() => openVideoStudio(id, 'trim')}>
                    <ImagePlus className="h-3.5 w-3.5" strokeWidth={1.75} />
                  </TopBarIconBtn>

                  <TopBarIconBtn
                    label="提取音轨为音频节点"
                    active={extractingAudio}
                    onClick={() => void handleExtractAudio()}
                  >
                    {extractingAudio ? (
                      <Loader2 className="h-3.5 w-3.5 animate-spin" strokeWidth={1.75} />
                    ) : (
                      <AudioLines className="h-3.5 w-3.5" strokeWidth={1.75} />
                    )}
                  </TopBarIconBtn>

                  <TopBarIconBtn label="字幕烧录" onClick={() => openVideoStudio(id, 'trim')}>
                    <Captions className="h-3.5 w-3.5" strokeWidth={1.75} />
                  </TopBarIconBtn>

                  <TopBarIconBtn label="重拍/延长" onClick={() => openVideoStudio(id, 'retake')}>
                    <Camera className="h-3.5 w-3.5" strokeWidth={1.75} />
                  </TopBarIconBtn>

                  <TopBarIconBtn label="视频替换与移除" onClick={() => openVideoStudio(id, 'replace')}>
                    <Wand2 className="h-3.5 w-3.5" strokeWidth={1.75} />
                  </TopBarIconBtn>
                </>
              )}

              {canMutateNode && !isBusy && !hasTimelineSpec && (
                <TopBarIconBtn
                  label="替换视频"
                  onClick={() => fileUploadInputRef.current?.click()}
                >
                  <Upload className="h-3.5 w-3.5" strokeWidth={1.75} />
                </TopBarIconBtn>
              )}

              <span className="mx-0.5 h-4 w-px bg-line" />
            </>
          )}

          {canEditActiveCanvas && !lockedByAgent && (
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
              {hasVideo && <span className="mx-0.5 h-4 w-px bg-line" />}
            </>
          )}

          {hasVideo && (
            <NodeToolbarCommonActions
              savedFlag={savedFlag}
              onSaveAsset={() => void handleSaveAsset()}
              onDownload={handleDownload}
              downloadLabel="下载视频"
              onFullscreen={() => openFullscreenNode(id, false)}
              fullscreenLabel="全屏播放"
            />
          )}
        </div>
      </NodeToolbar>
      )}

      {/* External Header Row Above Card */}
      <NodeHeaderBar
        nodeId={id}
        title={data.title}
        defaultTitle="Video"
        Icon={Video}
        modality="video"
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
        extraBadge={
          hasTimelineSpec ? (
            <Badge tone="accent">
              {hasVideo ? '成片工程' : '时间轴草稿'}
              {timelineRevision > 0 ? ` r${timelineRevision}` : ''}
            </Badge>
          ) : activeIsDraft && hasVideo ? (
            <Badge tone="warn">样片 480P</Badge>
          ) : null
        }
        renderVersionContent={(v) => (
          <span className="truncate">
            v{v.version} · {formatVideoResolutionDisplay(v.resolution || '720p')}
          </span>
        )}
      />

      {/* Left & Right '+' Branching Menus */}
      <NodeBranchMenus
        nodeId={id}
        leftBranchOpen={leftBranchOpen}
        setLeftBranchOpen={setLeftBranchOpen}
        rightBranchOpen={rightBranchOpen}
        setRightBranchOpen={setRightBranchOpen}
        leftItems={activeLeftContextItems}
        rightItems={VIDEO_RIGHT_GENERATE_ITEMS}
        hideLeftBranch={isUploadedVideo}
      />

      {/* Main Video Card */}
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
            isUploadedVideo || Boolean(data.locked) || lockedByAgent || status === 'generating'
          }
        />

        <div
          style={{ width: displayCardSize.w, height: displayCardSize.h }}
          onMouseEnter={(e) => {
            clearHoverIntentTimer();
            if (isRealVideo && hasVideo && e.buttons === 0 && !dragging && !isLowDetail) {
              hoverIntentTimerRef.current = window.setTimeout(() => {
                hoverIntentTimerRef.current = null;
                setHoverPreviewVideo(true);
              }, 180);
            }
          }}
          onMouseLeave={() => {
            clearHoverIntentTimer();
            if (hoverPreviewVideo) {
              setHoverPreviewVideo(false);
            }
          }}
          onContextMenu={(e) => {
            e.preventDefault();
            e.stopPropagation();
            if (refPick.active) return;
            setCtxMenuPos({ x: e.clientX, y: e.clientY });
          }}
          onDragOver={(e) => {
            if (
              !hasTimelineSpec &&
              canEditActiveCanvas &&
              !data.locked &&
              !lockedByAgent &&
              !isBusy &&
              isEligibleVideoDrag(e.dataTransfer)
            ) {
              e.preventDefault();
              e.dataTransfer.dropEffect = 'copy';
              if (!isDragOver) setIsDragOver(true);
            } else if (
              hasTimelineSpec &&
              canEditActiveCanvas &&
              !data.locked &&
              !lockedByAgent &&
              !isBusy &&
              isEligibleVideoDrag(e.dataTransfer)
            ) {
              e.preventDefault();
              e.dataTransfer.dropEffect = 'copy';
              if (isDragOver) setIsDragOver(false);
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
            clearHoverIntentTimer();
            if (hoverPreviewVideo) {
              setHoverPreviewVideo(false);
            }
            if (hasVideo) {
              openFullscreenNode(id, false);
            } else if (hasTimelineSpec) {
              openStoryboardPlayer({ timelineNodeId: id });
            } else if (
              !isPlannedOrSkippedEmptyVideo &&
              canEditActiveCanvas &&
              !data.locked &&
              !lockedByAgent &&
              !isBusy
            ) {
              fileUploadInputRef.current?.click();
            }
          }}
          className={`lumen-node-card relative flex items-center justify-center overflow-hidden rounded-[12px] border border-line bg-panel shadow-lm-sm transition-[width,height,border-color,opacity] duration-180 group-hover:border-line-strong ${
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
          {isWaitingApproval && <NodeCardWaitingOverlay hasContent={hasVideo} />}

          {hasVideo ? (
            <>
              {effectivePosterUrl ? (
                <img
                  src={effectivePosterUrl}
                  alt={data.title || 'Video'}
                  loading="lazy"
                  decoding="async"
                  draggable={false}
                  onLoad={(e) => {
                    const nw = e.currentTarget.naturalWidth;
                    const nh = e.currentTarget.naturalHeight;
                    if (nw > 0 && nh > 0) {
                      const fitted = fitNaturalMediaDims(nw, nh, { w: 336, h: 189 });
                      if (
                        !naturalSize ||
                        Math.abs(naturalSize.w - fitted.w) > 2 ||
                        Math.abs(naturalSize.h - fitted.h) > 2
                      ) {
                        setNaturalSize(fitted);
                      }
                      if (
                        !data.cardWidth ||
                        !data.cardHeight ||
                        Math.abs(data.cardWidth - fitted.w) > 2 ||
                        Math.abs(data.cardHeight - fitted.h) > 2
                      ) {
                        persistNodeSize(id, fitted.w, fitted.h, { recordHistory: false });
                      }
                    }
                  }}
                  className="h-full w-full object-cover select-none"
                />
              ) : (
                <div className="flex h-full w-full items-center justify-center bg-black/80">
                  <Video className="h-8 w-8 text-white/40" strokeWidth={1.5} />
                </div>
              )}

              {isRealVideo && hoverPreviewVideo && !dragging && (
                <HoverPreviewVideo
                  src={videoUrl}
                  poster={effectivePosterUrl || undefined}
                  onMeta={(dur, nw, nh) => {
                    if (Number.isFinite(dur) && dur > 0) {
                      setVideoDuration(dur);
                    }
                    if (nw > 0 && nh > 0) {
                      const fitted = fitNaturalMediaDims(nw, nh, { w: 336, h: 189 });
                      if (
                        !naturalSize ||
                        Math.abs(naturalSize.w - fitted.w) > 2 ||
                        Math.abs(naturalSize.h - fitted.h) > 2
                      ) {
                        setNaturalSize(fitted);
                      }
                      if (
                        !data.cardWidth ||
                        !data.cardHeight ||
                        Math.abs(data.cardWidth - fitted.w) > 2 ||
                        Math.abs(data.cardHeight - fitted.h) > 2
                      ) {
                        persistNodeSize(id, fitted.w, fitted.h, { recordHistory: false });
                      }
                    }
                  }}
                />
              )}

              {canEditActiveCanvas && !data.locked && !lockedByAgent && !isBusy && !hasTimelineSpec && (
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

              <span className="pointer-events-none absolute bottom-2 left-2 z-10 rounded-[6px] border border-white/15 bg-black/75 px-2 py-0.5 text-[11px] font-medium tabular-nums text-white">
                ▶ {videoCornerBadgeText}
                {hasTimelineSpec && timelineVideoCount > 0 ? ` · ${timelineVideoCount}镜` : ''}
              </span>

              {canTwoStepDraftUpscale ? (
                <div className="nodrag absolute right-2 bottom-2 z-20 inline-flex items-center gap-1">
                  <button
                    type="button"
                    onMouseDown={(e) => e.preventDefault()}
                    onClick={(e) => {
                      e.stopPropagation();
                      void handleDraftUpscale('1080p');
                    }}
                    title="基于当前 480p 样片直接升清为 1080p 正式版（保持构图与运镜一致，样片 14 天内有效）"
                    className="inline-flex items-center gap-1 rounded-full border border-accent/45 bg-accent/95 px-2.5 py-1 text-[11px] font-medium text-white shadow-lm-sm transition-colors hover:bg-accent cursor-pointer"
                  >
                    <Sparkles className="h-3 w-3 shrink-0" strokeWidth={2} />
                    <span>升清 1080p</span>
                  </button>
                  <button
                    type="button"
                    onMouseDown={(e) => e.preventDefault()}
                    onClick={(e) => {
                      e.stopPropagation();
                      void handleDraftUpscale('4k');
                    }}
                    title="基于当前 480p 样片直接升清为 4K 超清正式版（4K 并发限 1，样片 14 天内有效）"
                    className="inline-flex items-center gap-1 rounded-full border border-white/25 bg-black/80 px-2.5 py-1 text-[11px] font-medium text-white shadow-lm-sm transition-colors hover:border-accent/60 hover:bg-black/90 cursor-pointer"
                  >
                    <span>升清 4K</span>
                  </button>
                </div>
              ) : isDraftUpscaleEligibleBase && isDraftUpscaleExpired ? (
                <div className="nodrag absolute right-2 bottom-2 z-20 inline-flex items-center gap-1">
                  <button
                    type="button"
                    disabled
                    title="样片已超 14 天有效期"
                    className="inline-flex cursor-not-allowed items-center gap-1 rounded-full border border-white/15 bg-black/75 px-2.5 py-1 text-[11px] font-medium text-white/55"
                  >
                    <span>样片已过期</span>
                  </button>
                  <button
                    type="button"
                    onMouseDown={(e) => e.preventDefault()}
                    onClick={(e) => {
                      e.stopPropagation();
                      handlePromoteDraftTo1080p();
                    }}
                    title="样片已超 14 天有效期，可切换为 1080p 重新生成正式片"
                    className="rounded-[6px] border border-white/20 bg-black/75 px-2 py-1 text-[11px] font-medium text-white transition-colors hover:bg-black/85 cursor-pointer"
                  >
                    重跑 1080P
                  </button>
                </div>
              ) : (
                canEditActiveCanvas &&
                !data.locked &&
                !lockedByAgent &&
                activeIsDraft &&
                modelCaps.supportsDraft &&
                !isBusy && (
                  <button
                    type="button"
                    onMouseDown={(e) => e.preventDefault()}
                    onClick={(e) => {
                      e.stopPropagation();
                      handlePromoteDraftTo1080p();
                    }}
                    className="nodrag absolute right-2 bottom-2 z-20 rounded-[6px] border border-white/20 bg-black/75 px-2 py-1 text-[11px] font-medium text-white transition-colors hover:bg-black/85 cursor-pointer"
                  >
                    升级正式片 1080P
                  </button>
                )
              )}
            </>
          ) : hasTimelineSpec ? (
            <button
              type="button"
              onPointerDown={(e) => e.stopPropagation()}
              onClick={(e) => {
                e.stopPropagation();
                if (!refPick.active) {
                  openStoryboardPlayer({ timelineNodeId: id });
                }
              }}
              className="nodrag flex h-full w-full flex-col items-center justify-center gap-2 bg-gradient-to-br from-accent-soft/45 via-panel to-control/55 px-4 text-center transition-colors hover:from-accent-soft/75 select-none cursor-pointer"
            >
              <div className="flex h-10 w-10 items-center justify-center rounded-[12px] border border-accent/30 bg-panel/90 text-accent shadow-lm-sm">
                <Clapperboard className="h-5 w-5" strokeWidth={1.75} />
              </div>
              <span className="text-[12px] font-medium text-fg">
                时间轴草稿 · 点击进入剪辑台渲染
              </span>
              <span className="text-[11px] text-fg-muted tabular-nums">
                {timelineVideoCount} 个镜头{timelineRevision > 0 ? ` · r${timelineRevision}` : ''}
              </span>
            </button>
          ) : isBusy ? (
            <div className="flex h-full w-full flex-col items-center justify-center gap-2 px-4 text-center select-none">
              <div
                className={`flex h-9 w-9 items-center justify-center rounded-full border ${
                  isGracefulLandingBusy
                    ? 'border-warn/35 bg-warn/12 text-warn'
                    : 'border-accent/30 bg-accent-soft/60 text-accent'
                }`}
              >
                <Loader2 className="h-4 w-4 animate-spin" strokeWidth={2} />
              </div>
              <div className="flex max-w-full flex-wrap items-center justify-center gap-1.5 text-[12px] font-medium text-fg">
                <span className="max-w-[140px] truncate rounded-[6px] border border-line bg-control/80 px-1.5 py-0.5 text-[11px] text-fg-muted">
                  {busyModelLabel}
                </span>
                <span className={isGracefulLandingBusy ? 'text-warn' : 'text-accent'}>
                  {busyStageLabel}
                </span>
                <span className="tabular-nums text-fg-muted">{Math.max(8, progress)}%</span>
              </div>
              <div className="flex items-center gap-2 text-[11px] tabular-nums text-fg-faint">
                <span>已耗时 {busyElapsedLabel}</span>
                {runtime?.message && !runtime.message.includes('排队') && (
                  <span className="max-w-[160px] truncate">· {runtime.message}</span>
                )}
              </div>
            </div>
          ) : isPlannedOrSkippedEmptyVideo ? (
            <div className="flex h-full w-full flex-col items-center justify-center gap-2 px-4 py-2.5 text-center select-none">
              <span
                title={videoSkipReasonTip}
                className={`inline-flex items-center gap-1.5 rounded-full border px-2.5 py-0.5 text-[11px] font-medium ${
                  isVideoExplicitSkipped
                    ? 'border-warn/35 bg-warn/12 text-amber-800 dark:text-warn'
                    : 'border-accent/35 bg-accent-soft text-accent'
                }`}
              >
                <span
                  className={`h-1.5 w-1.5 shrink-0 rounded-full ${
                    isVideoExplicitSkipped ? 'bg-warn' : 'bg-accent'
                  }`}
                />
                <span>{isVideoExplicitSkipped ? '已跳过 · 待生成' : '待生成镜头'}</span>
              </span>

              <p
                title={plannedVideoPromptText}
                className="line-clamp-2 max-w-full text-[11.5px] leading-relaxed text-fg-muted"
              >
                {plannedVideoPromptText}
              </p>

              {canMutateNode && (
                <div
                  onPointerDown={(e) => e.stopPropagation()}
                  onClick={(e) => e.stopPropagation()}
                  className="nodrag flex items-center gap-2.5"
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
                    或上传视频
                  </button>
                </div>
              )}
            </div>
          ) : (
            <div className="flex h-full w-full flex-col items-center justify-center gap-2 px-4 text-center select-none">
              <span className="text-[12px] text-fg-faint">
                {canEditActiveCanvas ? '拖入或点击上传视频' : '暂无视频内容'}
              </span>
              {canEditActiveCanvas && !data.locked && !lockedByAgent && (
                <div
                  className="nodrag mt-0.5"
                  onPointerDown={(e) => e.stopPropagation()}
                  onClick={(e) => e.stopPropagation()}
                >
                  <NodeEmptyUploadPill
                    onUploadClick={() => fileUploadInputRef.current?.click()}
                  />
                </div>
              )}
            </div>
          )}

          {isBusy && (hasVideo || hasTimelineSpec || isGracefulLandingBusy || canEditActiveCanvas) && (
            <div
              title={runtime?.message}
              onPointerDown={(e) => e.stopPropagation()}
              onClick={(e) => e.stopPropagation()}
              className={`nodrag absolute right-2 bottom-2 z-20 inline-flex max-w-[calc(100%-16px)] items-center gap-1.5 rounded-[6px] px-2 py-1 text-[11px] font-medium tabular-nums ${
                isGracefulLandingBusy
                  ? 'border border-warn/35 bg-elevated/95 text-amber-800 dark:text-warn shadow-lm-sm'
                  : hasVideo
                    ? 'border border-white/15 bg-black/75 text-white'
                    : 'border border-line bg-elevated/95 text-accent shadow-lm-sm'
              }`}
            >
              {(hasVideo || hasTimelineSpec || isGracefulLandingBusy) && (
                <>
                  <Loader2 className="h-3 w-3 shrink-0 animate-spin" strokeWidth={1.75} />
                  <span className="truncate">
                    {isGracefulLandingBusy
                      ? `收尾落盘中 · ${busyElapsedLabel}`
                      : `${busyStageLabel} ${Math.max(8, progress)}% · ${busyElapsedLabel}`}
                  </span>
                </>
              )}
              {canEditActiveCanvas && (
                <button
                  type="button"
                  disabled={cancellingGen}
                  onPointerDown={(e) => e.stopPropagation()}
                  onClick={(e) => {
                    e.stopPropagation();
                    void handleCancelNodeGeneration();
                  }}
                  title="放弃当前等待中的生成任务并释放并发槽位"
                  className="inline-flex shrink-0 items-center gap-0.5 rounded-[5px] border border-current/25 bg-black/10 px-1.5 py-0.5 text-[10px] font-semibold transition-colors hover:border-danger hover:bg-danger hover:text-white disabled:opacity-50 cursor-pointer"
                >
                  <X className="h-2.5 w-2.5" strokeWidth={2.2} />
                  <span>{cancellingGen ? '放弃中' : '放弃'}</span>
                </button>
              )}
            </div>
          )}

          {status === 'failed' && !isBusy && (
            <NodeErrorBanner
              message={runtime?.message || data.output?.error || '生成失败'}
              canRetry={canMutateNode}
              onRetry={() => {
                if (lastRunWasDraftUpscaleRef.current && canTwoStepDraftUpscale) {
                  void handleDraftUpscale(lastRunWasDraftUpscaleRef.current);
                } else {
                  void handleRunGenerate();
                }
              }}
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
          {(() => {
            const liveVideoRefs =
              isAudioLipSyncMode || isHailuo23Fast
                ? getEffectiveVideoRefCounts()
                : { images: 0, videos: 0, audios: 0 };
            const liveLipSyncRefs = liveVideoRefs;
            const canGenerateLipSync =
              liveLipSyncRefs.images === 1 &&
              liveLipSyncRefs.audios === 1 &&
              liveLipSyncRefs.videos === 0;
            const hailuoFastMissingFirstFrame = isHailuo23Fast && liveVideoRefs.images < 1;
            return (
              <>
                <div>
                  {!isAudioLipSyncMode && videoMode === 'first_last' ? (
                    <div className="mb-2.5 flex flex-wrap items-center gap-2">
                      <div className="inline-flex items-center gap-1.5 rounded-[8px] border border-line bg-control/70 p-1">
                        <KeyframeSlotPill
                          slotLabel="首帧"
                          frame={firstFrame}
                          onPick={() => handleStartFramePick('first')}
                          onClear={() => handleSetFrame('first', null)}
                        />

                        {!isHailuo23 && (
                          <>
                            <button
                              type="button"
                              onClick={handleSwapFrames}
                              disabled={!firstFrame && !lastFrame}
                              title="互换首帧与尾帧"
                              className="flex h-6 w-6 shrink-0 items-center justify-center rounded-[6px] text-fg-muted transition-colors hover:bg-panel hover:text-fg disabled:pointer-events-none disabled:opacity-40 cursor-pointer"
                            >
                              <ArrowLeftRight className="h-3.5 w-3.5" strokeWidth={1.75} />
                            </button>

                            <KeyframeSlotPill
                              slotLabel="尾帧"
                              frame={lastFrame}
                              onPick={() => handleStartFramePick('last')}
                              onClear={() => handleSetFrame('last', null)}
                            />
                          </>
                        )}
                      </div>
                      {isHailuo23 && (
                        <span className="text-[11px] text-fg-faint">
                          仅支持单张首帧（首尾帧过渡请用 MiniMax H3）
                        </span>
                      )}
                    </div>
                  ) : (
                    <NodeUpstreamRefStrip
                      upstreamRefs={upstreamRefs}
                      allowVideoThumb={!isAudioLipSyncMode}
                      indexBadgeModalities={videoIndexBadgeModalities}
                      imageIndexPrefix={videoImageIndexPrefix}
                      onAddRefClick={() => {
                        setModelMenuOpen(false);
                        setSettingsMenuOpen(false);
                        startRefPickSession({
                          targetNodeId: id,
                          targetTitle: data.title || 'Video',
                          allowedModalities: allowedVideoRefModalities,
                          initialSelectedIds: upstreamRefs
                            .filter((u) => allowedVideoRefModalities.includes(u.modality))
                            .map((u) => u.nodeId),
                        });
                      }}
                      addButtonTitle={
                        isAudioLipSyncMode
                          ? '在画布中选择 1 张人像图 + 1 段人声音频（≤20s）'
                          : '在画布中多选参考节点'
                      }
                      countLabel={upstreamRefs.length > 0 ? `参考 ${upstreamRefs.length} 项` : null}
                    />
                  )}

                  {!isAudioLipSyncMode && hailuoFastMissingFirstFrame && (
                    <div className="mb-2 flex flex-wrap items-center justify-between gap-2 rounded-[8px] border border-warn/35 bg-warn/10 px-2.5 py-1.5 text-[11.5px] text-warn">
                      <span>
                        Hailuo 2.3 Fast 仅支持首帧图生视频，请先连入 1 张首帧图片（纯文生视频请使用标准版或 MiniMax H3）
                      </span>
                      <button
                        type="button"
                        onClick={() => handleSelectModel('minimax:MiniMax-Hailuo-2.3')}
                        className="shrink-0 font-medium text-accent hover:underline cursor-pointer"
                      >
                        切为 Hailuo 2.3 标准版
                      </button>
                    </div>
                  )}

                  {isAudioLipSyncMode ? (
                    <div className="mb-2.5 rounded-[9px] border border-line bg-panel/80 px-3 py-2.5 text-[12px]">
                      <div className="font-medium text-fg">
                        人像口型直驱：连入 1 张人像图 + 1 段人声音频（≤20s），无需填写提示词
                      </div>
                      <div className="mt-1.5 flex flex-wrap items-center gap-2 text-[11px]">
                        <span
                          className={`inline-flex items-center gap-1 rounded-[5px] border px-1.5 py-0.5 font-medium ${
                            liveLipSyncRefs.images === 1
                              ? 'border-ok/30 bg-ok/10 text-ok'
                              : liveLipSyncRefs.images > 1
                                ? 'border-warn/35 bg-warn/10 text-warn'
                                : 'border-line bg-control text-fg-faint'
                          }`}
                        >
                          {liveLipSyncRefs.images === 1
                            ? '✓ 人像图已就绪'
                            : liveLipSyncRefs.images > 1
                              ? `人像图已连 ${liveLipSyncRefs.images} 张（限 1 张）`
                              : '人像图待连入'}
                        </span>
                        <span className="text-fg-faint">·</span>
                        <span
                          className={`inline-flex items-center gap-1 rounded-[5px] border px-1.5 py-0.5 font-medium ${
                            liveLipSyncRefs.audios === 1
                              ? 'border-ok/30 bg-ok/10 text-ok'
                              : liveLipSyncRefs.audios > 1
                                ? 'border-warn/35 bg-warn/10 text-warn'
                                : 'border-line bg-control text-fg-faint'
                          }`}
                        >
                          {liveLipSyncRefs.audios === 1
                            ? '✓ 人声音频已就绪'
                            : liveLipSyncRefs.audios > 1
                              ? `人声音频已连 ${liveLipSyncRefs.audios} 段（限 1 段）`
                              : '人声音频待连入'}
                        </span>
                      </div>
                    </div>
                  ) : (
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
                          isKlingOmniVideoModel(selectedModel)
                            ? '输入运镜与动作描述，可用 <<<image_1>>> / <<<video_1>>> 或 @角色 引用参考素材'
                            : isWan30VideoModel(selectedModel)
                              ? '输入运镜与动作描述，可用 图1 / 视频1 / 音频1 或 @角色 引用参考素材'
                              : '输入运镜与动作描述，输入 @ 引用角色或节点'
                        }
                        className="w-full resize-none bg-transparent text-[13px] leading-relaxed text-fg placeholder:text-fg-faint outline-none"
                      />

                      {atMatch && mentionCandidates.length > 0 && (
                        <div
                          data-lumen-popover="at-ref"
                          style={{ zIndex: LAYERS.INLINE_POPOVER }}
                          className="absolute bottom-full left-0 mb-1.5"
                        >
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
                  )}
                </div>

                <div className="flex flex-wrap items-center justify-between gap-2 pt-1">
                  <div className="flex flex-wrap items-center gap-1.5">
                    <div data-lumen-popover="model" className="relative">
                      <Chip
                        active={modelMenuOpen}
                        onClick={() => {
                          setModelMenuOpen((v) => !v);
                          setSettingsMenuOpen(false);
                        }}
                      >
                        <VideoModelIcon accent={activeModelMeta.accent} />
                        <span>{activeModelMeta.label}</span>
                        <ChevronDown className="h-3 w-3 opacity-70" strokeWidth={1.75} />
                      </Chip>

                      {modelMenuOpen && (
                        <div
                          style={{ zIndex: LAYERS.INLINE_POPOVER }}
                          className={`${menuPopDirectionCls} nodrag nopan absolute left-0 max-h-[340px] w-[288px] overflow-y-auto overscroll-contain rounded-[12px] border border-line-strong bg-elevated p-1.5 shadow-lm-lg`}
                        >
                          {(() => {
                            const menuRefCounts = getEffectiveVideoRefCounts();
                            return VIDEO_MODELS.map((m) => {
                              const isSel = m.id === selectedModel;
                              const switchBlockReason = isSel
                                ? null
                                : getVideoMenuSwitchBlockReason(m.id, menuRefCounts);
                              const isProviderReady =
                                !providerStatus.loaded ||
                                isNodeModelProviderConfigured('video', m.id, providerStatus);
                              const missingHint = !isProviderReady
                                ? getMissingProviderHintForNodeModel('video', m.id)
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
                                      <VideoModelIcon accent={m.accent} />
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
                                        <div className="mt-1 text-[11px] text-warn">
                                          {missingHint}
                                        </div>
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

                    {isAudioLipSyncMode ? (
                      <SegmentedControl
                        size="sm"
                        value={
                          resolutionOptions.some((o) => o.value === resolution)
                            ? resolution
                            : resolutionOptions[resolutionOptions.length - 1].value
                        }
                        onChange={handleSelectResolution}
                        options={resolutionOptions}
                      />
                    ) : (
                      <div data-lumen-popover="settings" className="relative">
                        <Chip
                          active={settingsMenuOpen}
                          title="配置生成方式、比例、清晰度、时长与音频"
                          onClick={() => {
                            setSettingsMenuOpen((v) => !v);
                            setModelMenuOpen(false);
                          }}
                        >
                          <span className="tabular-nums">
                            {activeModeLabel} ·{' '}
                            {isRatioLockedByMode
                              ? '自动对齐输入'
                              : formatVideoRatioLabel(effectiveDisplayRatio)}{' '}
                            · {formatVideoResolutionDisplay(resolution)} ·{' '}
                            {isDurationLockedByMode
                              ? '自动对齐'
                              : duration === -1
                                ? '自适应'
                                : `${duration}s`}
                          </span>
                          {modelCaps.supportsAudioGenerate &&
                            (audioOn ? (
                              <Volume2 className="h-3.5 w-3.5 shrink-0" strokeWidth={1.75} />
                            ) : (
                              <VolumeX
                                className="h-3.5 w-3.5 shrink-0 opacity-60"
                                strokeWidth={1.75}
                              />
                            ))}
                        </Chip>

                        {settingsMenuOpen && (
                          <div
                            style={{ zIndex: LAYERS.INLINE_POPOVER }}
                            className={`${menuPopDirectionCls} absolute left-0 max-h-[min(420px,calc(var(--lumen-stage-h,100vh)-180px))] w-[356px] max-w-[calc(var(--lumen-stage-w,100vw)-112px)] space-y-3 overflow-y-auto overscroll-contain rounded-[12px] border border-line-strong bg-elevated p-3.5 text-fg shadow-lm-lg`}
                          >
                            <div>
                              <div className="mb-1.5 flex items-center justify-between text-[11px] font-medium text-fg-muted">
                                <span>生成方式</span>
                                <span
                                  title="多参考模式支持同时引用上游图片、视频、音频和文本（左侧接入视频节点即可显示视频编辑/延长）"
                                  className="inline-flex items-center gap-1 text-fg-faint"
                                >
                                  <Info className="h-3 w-3" strokeWidth={1.75} />
                                  <span>
                                    {hasUpstreamVideo && modelCaps.supportsEditExtend
                                      ? '支持编辑/延长'
                                      : '多模态参考'}
                                  </span>
                                </span>
                              </div>
                              <SegmentedControl
                                size="sm"
                                fullWidth
                                value={
                                  videoModeOptions.some((o) => o.value === videoMode)
                                    ? videoMode
                                    : (videoModeOptions[0]?.value ?? 'first_last')
                                }
                                onChange={handleSelectMode}
                                options={videoModeOptions}
                              />
                            </div>

                            <div>
                              <div className="mb-1.5 flex items-center justify-between gap-2 text-[11px] font-medium text-fg-muted">
                                <span>画面比例</span>
                                {isRatioLockedByMode && (
                                  <Badge tone="accent" className="text-[10px]">
                                    自动对齐输入
                                  </Badge>
                                )}
                              </div>
                              <div
                                className={`grid gap-1 ${
                                  displayedRatioSpecs.length <= 3
                                    ? 'grid-cols-3'
                                    : displayedRatioSpecs.length <= 4
                                      ? 'grid-cols-4'
                                      : displayedRatioSpecs.length <= 6
                                        ? 'grid-cols-6'
                                        : 'grid-cols-7'
                                } ${isRatioLockedByMode ? 'opacity-50' : ''}`}
                              >
                                {displayedRatioSpecs.map((sp) => {
                                  const isAct = isRatioLockedByMode
                                    ? sp.ratio === 'adaptive'
                                    : effectiveDisplayRatio === sp.ratio;
                                  return (
                                    <button
                                      key={sp.ratio}
                                      type="button"
                                      disabled={isRatioLockedByMode}
                                      title={
                                        isRatioLockedByMode
                                          ? 'Seedance 旗舰模型首尾帧 / 编辑 / 延长模式自动沿用输入画幅'
                                          : undefined
                                      }
                                      onClick={() => handleSelectRatio(sp.ratio)}
                                      className={`flex flex-col items-center justify-center gap-1 rounded-[8px] border py-1.5 transition-colors ${
                                        isRatioLockedByMode
                                          ? 'cursor-not-allowed'
                                          : 'cursor-pointer'
                                      } ${
                                        isAct
                                          ? 'border-accent/40 bg-accent-soft text-accent'
                                          : 'border-line bg-control text-fg-muted hover:border-line-strong hover:text-fg'
                                      }`}
                                    >
                                      <MiniRatioFrame
                                        iconW={sp.iconW}
                                        iconH={sp.iconH}
                                        active={isAct}
                                      />
                                      <span className="text-[10px] font-medium tabular-nums">
                                        {sp.label}
                                      </span>
                                    </button>
                                  );
                                })}
                              </div>
                            </div>

                            <div>
                              <div className="mb-1.5 flex items-center justify-between text-[11px] font-medium text-fg-muted">
                                <span>清晰度</span>
                                {isKlingStdProModel && (
                                  <span className="text-[10px] text-fg-faint">
                                    {resolution === '1080p' ? '高品质 pro' : '标准版 std'}
                                  </span>
                                )}
                              </div>
                              <SegmentedControl
                                size="sm"
                                fullWidth
                                value={
                                  resolutionOptions.some((o) => o.value === resolution)
                                    ? resolution
                                    : resolutionOptions[resolutionOptions.length - 1].value
                                }
                                onChange={handleSelectResolution}
                                options={resolutionOptions}
                              />
                            </div>

                            <div>
                              <div className="mb-1.5 flex items-center justify-between text-[11px] font-medium text-fg-muted">
                                <span className="inline-flex items-center gap-1.5">
                                  <span>
                                    生成时长
                                    <span className="ml-1 text-[10px] text-fg-faint">
                                      {hasDiscreteDurationsOnly
                                        ? `（${durationPresets.map((d) => `${d}s`).join(' / ')}）`
                                        : `（${modelCaps.minDuration} ~ ${modelCaps.maxDuration}s）`}
                                    </span>
                                  </span>
                                  {isHailuo23Locked1080p && (
                                    <span className="rounded-[4px] bg-warn/14 px-1.5 py-0.5 text-[10px] font-medium text-warn">
                                      1080P 仅支持 6s
                                    </span>
                                  )}
                                </span>
                                {isDurationLockedByMode ? (
                                  <Badge tone="accent" className="text-[10px]">
                                    自动对齐输入
                                  </Badge>
                                ) : (
                                  <span className="tabular-nums text-fg">
                                    {duration === -1 ? '自适应' : `${duration}s`}
                                  </span>
                                )}
                              </div>
                              <div
                                className={`space-y-2 ${isDurationLockedByMode ? 'opacity-50' : ''}`}
                              >
                                <div
                                  style={{
                                    gridTemplateColumns: `repeat(${Math.max(1, Math.min(9, totalDurationChipCount))}, minmax(0, 1fr))`,
                                  }}
                                  className="grid gap-0.5 rounded-[8px] border border-line bg-control p-0.5"
                                >
                                  {modelCaps.supportsAdaptiveDuration && (
                                    <button
                                      type="button"
                                      disabled={isDurationLockedByMode}
                                      onClick={() => handleSelectDuration(-1)}
                                      title={
                                        isDurationLockedByMode
                                          ? 'Seedance 旗舰模型视频编辑模式自动保持与原视频一致的时长'
                                          : '由模型根据脚本与参考素材自动决定时长'
                                      }
                                      className={`h-6 rounded-[6px] text-[10px] font-medium transition-colors ${
                                        isDurationLockedByMode
                                          ? 'cursor-not-allowed'
                                          : 'cursor-pointer'
                                      } ${
                                        isDurationLockedByMode || duration === -1
                                          ? 'bg-panel text-fg ring-1 ring-line-strong shadow-lm-sm dark:bg-elevated'
                                          : 'text-fg-muted hover:text-fg'
                                      }`}
                                    >
                                      自适应
                                    </button>
                                  )}
                                  {durationPresets.map((sec) => {
                                    const isAct = !isDurationLockedByMode && duration === sec;
                                    return (
                                      <button
                                        key={sec}
                                        type="button"
                                        disabled={isDurationLockedByMode}
                                        onClick={() => handleSelectDuration(sec)}
                                        className={`h-6 rounded-[6px] text-[11px] font-medium tabular-nums transition-colors ${
                                          isDurationLockedByMode
                                            ? 'cursor-not-allowed'
                                            : 'cursor-pointer'
                                        } ${
                                          isAct
                                            ? 'bg-panel text-fg ring-1 ring-line-strong shadow-lm-sm dark:bg-elevated'
                                            : 'text-fg-muted hover:text-fg'
                                        }`}
                                      >
                                        {sec}s
                                      </button>
                                    );
                                  })}
                                </div>
                                {!hasDiscreteDurationsOnly && (
                                  <input
                                    type="range"
                                    min={modelCaps.minDuration}
                                    max={modelCaps.maxDuration}
                                    step={1}
                                    disabled={isDurationLockedByMode}
                                    value={
                                      duration === -1
                                        ? Math.min(
                                            modelCaps.maxDuration,
                                            Math.max(modelCaps.minDuration, 5),
                                          )
                                        : clampVideoDurationForModel(
                                            duration,
                                            selectedModel,
                                            resolution,
                                          )
                                    }
                                    onChange={(e) => handleSelectDuration(Number(e.target.value))}
                                    aria-label="视频生成时长"
                                    className={`h-1.5 w-full accent-[var(--lm-cta)] ${
                                      isDurationLockedByMode
                                        ? 'cursor-not-allowed'
                                        : 'cursor-pointer'
                                    }`}
                                  />
                                )}
                              </div>
                            </div>

                            {modelCaps.supportsAudioGenerate && (
                              <div className="flex items-center justify-between gap-3 rounded-[8px] border border-line bg-control/60 px-2.5 py-2">
                                <span className="text-[12px] font-medium text-fg">同步生成音频</span>
                                <Switch
                                  size="sm"
                                  checked={audioOn}
                                  onChange={handleSelectAudio}
                                  ariaLabel="同步生成音频"
                                />
                              </div>
                            )}

                            {(modelCaps.supportsMov || modelCaps.supportsWebSearch) && (
                              <div className="rounded-[8px] border border-line bg-control/40">
                                <button
                                  type="button"
                                  onClick={() => setAdvancedOpen((v) => !v)}
                                  className="flex w-full items-center justify-between gap-2 px-2.5 py-1.5 text-[11px] font-medium text-fg-muted transition-colors hover:text-fg cursor-pointer"
                                >
                                  <span className="inline-flex items-center gap-1">
                                    {advancedOpen ? (
                                      <ChevronDown className="h-3 w-3" strokeWidth={1.75} />
                                    ) : (
                                      <ChevronRight className="h-3 w-3" strokeWidth={1.75} />
                                    )}
                                    <span>高级选项</span>
                                  </span>
                                  <span className="text-[10px] text-fg-faint">
                                    {[
                                      modelCaps.supportsMov &&
                                      !isDraft480p &&
                                      outputFormat === 'mov'
                                        ? 'MOV'
                                        : '',
                                      canUseWebSearch && webSearchOn ? '联网参考' : '',
                                    ]
                                      .filter(Boolean)
                                      .join(' · ') || '封装 / 联网'}
                                  </span>
                                </button>

                                {advancedOpen && (
                                  <div className="space-y-2.5 border-t border-line px-2.5 py-2.5">
                                    {modelCaps.supportsMov && (
                                      <div>
                                        <div className="mb-1 text-[11px] font-medium text-fg-muted">
                                          输出封装
                                        </div>
                                        <SegmentedControl
                                          size="sm"
                                          fullWidth
                                          value={isDraft480p ? 'mp4' : outputFormat}
                                          onChange={(v) =>
                                            handleSelectOutputFormat(v as 'mp4' | 'mov')
                                          }
                                          options={VIDEO_OUTPUT_FORMAT_OPTIONS.map((opt) =>
                                            opt.value === 'mov' && isDraft480p
                                              ? {
                                                  ...opt,
                                                  disabled: true,
                                                  title: '480p 样片固定输出 MP4',
                                                }
                                              : opt,
                                          )}
                                        />
                                        {!isDraft480p && outputFormat === 'mov' && (
                                          <p className="mt-1 text-[10px] leading-snug text-warn">
                                            MOV 面向专业剪辑软件，浏览器可能无法直接预览，建议下载后查看。
                                          </p>
                                        )}
                                      </div>
                                    )}

                                    {modelCaps.supportsWebSearch && (
                                      <div
                                        title={
                                          canUseWebSearch
                                            ? '纯文生视频时可检索真实世界地标/新品/天气'
                                            : '仅纯文生视频（无图/视/音参考）时可用'
                                        }
                                        className={`flex items-center justify-between gap-2.5 ${
                                          !canUseWebSearch ? 'opacity-55' : ''
                                        }`}
                                      >
                                        <div className="min-w-0">
                                          <div className="flex items-center gap-1 text-[11px] font-medium text-fg">
                                            <Globe
                                              className="h-3 w-3 shrink-0 text-fg-muted"
                                              strokeWidth={1.75}
                                            />
                                            <span>联网参考</span>
                                          </div>
                                          {!canUseWebSearch && (
                                            <div className="text-[10px] leading-snug text-fg-faint">
                                              仅纯文生视频可用
                                            </div>
                                          )}
                                        </div>
                                        <Switch
                                          size="sm"
                                          disabled={!canUseWebSearch}
                                          checked={canUseWebSearch && webSearchOn}
                                          onChange={handleSelectWebSearch}
                                          ariaLabel="联网参考"
                                        />
                                      </div>
                                    )}
                                  </div>
                                )}
                              </div>
                            )}
                          </div>
                        )}
                      </div>
                    )}
                  </div>

                  {isAudioLipSyncMode ? (
                    <div className="flex items-center gap-1">
                      <button
                        type="button"
                        disabled={(!canGenerateLipSync && !isBusy) || isBusy}
                        onMouseDown={(e) => e.preventDefault()}
                        onClick={() => void handleRunGenerate()}
                        title={
                          canGenerateLipSync
                            ? '生成数字人口型视频'
                            : '请先连入 1 张人像图 + 1 段人声音频（≤20s）'
                        }
                        aria-label="生成数字人口型视频"
                        className="lm-press ml-0.5 inline-flex h-8 w-8 shrink-0 items-center justify-center rounded-full bg-cta text-cta-fg shadow-lm-cta transition-all hover:bg-cta-hover disabled:pointer-events-none disabled:opacity-45 cursor-pointer"
                      >
                        {isBusy ? (
                          <Loader2 className="h-4 w-4 animate-spin" />
                        ) : (
                          <ArrowUp className="h-4 w-4" strokeWidth={2} aria-hidden="true" />
                        )}
                      </button>
                    </div>
                  ) : (
                    <NodeComposerVoiceSendControls
                      dictating={dictating}
                      onToggleDictation={toggleDictation}
                      isBusy={isBusy}
                      hasPrompt={Boolean(localPrompt.trim() || (data.prompt ?? '').trim())}
                      sendDisabled={
                        isMiniMaxHailuo23FastModel(selectedModel) && liveVideoRefs.images === 0
                      }
                      sendTitle={
                        hailuoFastMissingFirstFrame
                          ? 'Hailuo 2.3 Fast 需先连入 1 张首帧图片'
                          : '生成视频 (Enter)'
                      }
                      onSend={() => void handleRunGenerate()}
                      polishing={polishing}
                      onPolish={() => void handlePolishPrompt()}
                      canUndoPolish={prePolishPrompt !== null && localPrompt !== prePolishPrompt}
                      onUndoPolish={handleUndoPolish}
                    />
                  )}
                </div>
              </>
            );
          })()}
        </div>
      </NodeToolbar>
      )}

      {ctxMenuPortal}
    </div>
  );
}

export const VideoMediaNode = memo(VideoMediaNodeComponent);
