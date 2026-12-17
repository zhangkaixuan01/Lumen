import { type DragEvent, memo, useEffect, useMemo, useRef, useState } from 'react';
import { NodeToolbar, Position, useStore, type NodeProps } from '@xyflow/react';
import {
  ArrowLeftRight,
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
import { useClampedToolbarOffset } from '@/components/canvas/nodes/shared/useClampedToolbarOffset';
import { useNodeMention } from '@/components/canvas/nodes/shared/useNodeMention';
import { AtMentionMenu } from '@/components/common/AtMentionMenu';
import { Badge, Chip, SegmentedControl, Switch } from '@/components/ui';
import {
  clampVideoDurationForModel,
  clampVideoResolutionForModel,
  formatVideoRatioLabel,
  getVideoModelCapabilities,
  getVideoRatioSpec,
  HAPPYWAN_VIDEO_DURATIONS,
  isHappyWanVideoModel,
  isSeedance20Model,
  isSeedance25FlagshipModel,
  isSeedance25FlashModel,
  resolveCanonicalNodeModel,
  SEEDANCE_20_VIDEO_DURATIONS,
  SEEDANCE_25_VIDEO_DURATIONS,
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
import {
  captureVideoFrameToFile,
  getCachedVideoPosterSnapshot,
  hasRealVideoPosterUrl,
  requestVideoPosterSnapshot,
  validateMediaUploadFile,
} from '@/lib/mediaTools';
import {
  enqueueNodeMutation,
  runWithoutTemporalHistory,
  useCanvasStore,
} from '@/store/useCanvasStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import type {
  LumenEdge,
  LumenEdgeData,
  LumenMediaNode,
  MediaNodeData,
  NodeModality,
  NodeStatus,
  PinColor,
} from '@/types/canvas';

export type { VideoMode, VideoRatio, VideoResolution };

const EMPTY_VIDEO_INCOMING_EDGES: LumenEdge[] = [];

function deriveVideoResolutionLabel(width: number, height: number): string {
  if (!Number.isFinite(width) || !Number.isFinite(height) || width <= 0 || height <= 0) {
    return '';
  }
  const shortSide = Math.min(width, height);
  if (shortSide >= 2100) return '4K';
  if (shortSide >= 1000) return '1080p';
  if (shortSide >= 680) return '720p';
  if (shortSide >= 460) return '480p';
  return `${Math.round(shortSide)}p`;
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

const ALLOWED_VIDEO_REF_MODALITIES = VIDEO_LEFT_CONTEXT_ITEMS.map((it) => it.modality);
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

function extractMediaUrlStrings(raw: unknown): string[] {
  if (!Array.isArray(raw)) return [];
  const urls: string[] = [];
  for (const item of raw) {
    if (typeof item === 'string') {
      const s = item.trim();
      if (s) urls.push(s);
    } else if (item && typeof item === 'object' && 'url' in item) {
      const s = String((item as Record<string, unknown>).url ?? '').trim();
      if (s) urls.push(s);
    }
  }
  return urls;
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
  const incomingEdges = useCanvasStore(
    (s) => s.incomingEdgesByTarget[id] ?? EMPTY_VIDEO_INCOMING_EDGES,
  );
  const incomingGraphMetaVersion = useCanvasStore((s) =>
    (s.incomingEdgesByTarget[id]?.length ?? 0) > 0 ? s.graphMetaVersion : -1,
  );
  const upstreamVideoFrameSig = useMemo(() => {
    void incomingGraphMetaVersion;
    if (incomingEdges.length === 0) return '';
    let slottedEdges: LumenEdge[] | null = null;
    for (let i = 0; i < incomingEdges.length; i += 1) {
      const slot = incomingEdges[i].data?.slot;
      if (slot === 'first_frame' || slot === 'last_frame') {
        if (!slottedEdges) slottedEdges = [];
        slottedEdges.push(incomingEdges[i]);
      }
    }
    if (!slottedEdges) return '';
    const nodes = useCanvasStore.getState().nodes;
    let sig = '';
    for (let i = 0; i < slottedEdges.length; i += 1) {
      const e = slottedEdges[i];
      const slot = e.data?.slot;
      for (let j = 0; j < nodes.length; j += 1) {
        const n = nodes[j];
        if (n.id === e.source && n.type === 'mediaNode' && n.data.modality === 'video') {
          sig += `${e.id}:${slot}:${n.data.output?.last_frame_url ?? ''}:${n.data.output?.thumbnail_url ?? ''}:${n.data.output?.url ?? ''}|`;
          break;
        }
      }
    }
    return sig;
  }, [incomingEdges, incomingGraphMetaVersion]);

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
  const [videoMode, setVideoMode] = useState<VideoMode>(() =>
    resolveVideoModeFromParams(data.params, hasSlottedIncomingKeyframe),
  );
  const [ratio, setRatio] = useState<VideoRatio>(
    getVideoRatioSpec(data.params?.ratio ?? data.output?.ratio).ratio,
  );
  const [naturalSize, setNaturalSize] = useState<{ w: number; h: number } | null>(
    data.cardWidth && data.cardHeight && hasVideo
      ? { w: data.cardWidth, h: data.cardHeight }
      : null,
  );
  const [resolution, setResolution] = useState<VideoResolution>(() =>
    clampVideoResolutionForModel(data.params?.resolution, data.model, '480p'),
  );
  const [duration, setDuration] = useState<number>(() =>
    clampVideoDurationForModel(data.params?.duration, data.model),
  );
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
  const toolbarClampX = useClampedToolbarOffset(
    bottomComposerPresence.mounted && !dragging,
    bottomToolbarRef,
  );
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
    allowedModalities: ALLOWED_VIDEO_REF_MODALITIES,
  });

  const { dictating, toggleDictation, stopDictation } = useNodeSpeechDictation({
    getCurrentPrompt: () => localPromptRef.current,
    onTranscript: setUserPrompt,
    focusElement: () => promptInputRef.current?.focus(),
  });

  useEffect(() => {
    if (!canEditVideoDictation || isLowDetail) {
      stopDictation({ discardPending: true });
    }
  }, [canEditVideoDictation, isLowDetail, stopDictation]);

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
    setVideoMode(resolveVideoModeFromParams(data.params, hasSlottedIncomingKeyframe));
    setRatio(getVideoRatioSpec(data.params?.ratio ?? data.output?.ratio).ratio);
    setResolution(clampVideoResolutionForModel(data.params?.resolution, data.model, '480p'));
    setDuration(clampVideoDurationForModel(data.params?.duration, data.model));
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
      hasSlottedIncomingKeyframe &&
      !isExplicitNonKeyframeVideoMode(data.params?.video_mode) &&
      videoMode !== 'first_last'
    ) {
      setVideoMode('first_last');
    }
  }, [hasSlottedIncomingKeyframe, data.params?.video_mode, videoMode]);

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
      const insideKey = popEl?.getAttribute('data-lumen-popover') ?? null;
      const popNode = popEl?.getAttribute('data-lumen-popover-node');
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
  const modelCaps = getVideoModelCapabilities(selectedModel);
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
      setVideoMode('reference');
      if (canEditActiveCanvas && !data.locked && !lockedByAgent) {
        const curParams = data.params ?? {};
        if (
          curParams.video_mode === 'edit' ||
          curParams.video_mode === 'extend' ||
          'omni_reference_task_type' in curParams
        ) {
          const nextParams: Record<string, unknown> = {
            ...curParams,
            video_mode: 'reference',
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
  const isSeedance25 =
    isSeedance25FlagshipModel(selectedModel) || isSeedance25FlashModel(selectedModel);
  const hasBoundKeyframe = Boolean(
    firstFrame?.url ||
      lastFrame?.url ||
      (typeof data.params?.first_frame_url === 'string' && data.params.first_frame_url.trim()) ||
      (typeof data.params?.last_frame_url === 'string' && data.params.last_frame_url.trim()),
  );
  const isRatioLockedByMode =
    isSeedance25 &&
    ((videoMode === 'first_last' && hasBoundKeyframe) ||
      videoMode === 'edit' ||
      videoMode === 'extend');
  const isDurationLockedByMode = isSeedance25 && videoMode === 'edit';
  const videoIndexBadgeModalities: readonly NodeModality[] = isHappyWanVideoModel(selectedModel)
    ? NO_INDEX_BADGES
    : ALL_VIDEO_INDEX_BADGES;
  const videoModeOptions = useMemo<{ value: VideoMode; label: string }[]>(() => {
    const base: { value: VideoMode; label: string }[] = [
      { value: 'first_last', label: '首尾帧' },
      { value: 'reference', label: '多参考' },
    ];
    if (hasUpstreamVideo && modelCaps.supportsEditExtend) {
      base.push(
        { value: 'edit', label: '视频编辑' },
        { value: 'extend', label: '视频延长' },
      );
    }
    return base;
  }, [hasUpstreamVideo, modelCaps.supportsEditExtend]);
  const resolutionOptions = useMemo(
    () =>
      modelCaps.resolutions.map((resOpt) => ({
        value: resOpt,
        label: resOpt === '4k' ? '4K' : resOpt,
      })),
    [modelCaps.resolutions],
  );
  const durationPresets = isHappyWanVideoModel(selectedModel)
    ? HAPPYWAN_VIDEO_DURATIONS
    : isSeedance20Model(selectedModel)
      ? SEEDANCE_20_VIDEO_DURATIONS
      : SEEDANCE_25_VIDEO_DURATIONS;
  const activeModeLabel =
    videoMode === 'first_last'
      ? '首尾帧'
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
    if (explicitLast) {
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
      } else if (!nextLast) {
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
    const nextLastUrl =
      connectedKeyframeRefs.length === 0 &&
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
    const nextMode = patch.video_mode ?? videoMode;
    const nextRes = clampVideoResolutionForModel(patch.resolution ?? resolution, selectedModel, '480p');
    const nextOutFmt = patch.output_format ?? outputFormat;
    const nextWebSearch = patch.web_search !== undefined ? patch.web_search : webSearchOn;
    const nextFirst =
      patch.first_frame_url !== undefined ? patch.first_frame_url : firstFrame?.url ?? null;
    const nextLast =
      patch.last_frame_url !== undefined ? patch.last_frame_url : lastFrame?.url ?? null;
    prevParamsFirstUrlRef.current = nextFirst;
    prevParamsLastUrlRef.current = nextLast;
    const nextIsDraft = modelCaps.supportsDraft && nextRes === '480p';
    const nextParams: Record<string, unknown> = {
      ...(data.params ?? {}),
      video_mode: nextMode,
      ratio: patch.ratio ?? ratio,
      resolution: nextRes,
      is_draft: nextIsDraft,
      duration: patch.duration ?? duration,
      generate_audio: patch.generate_audio ?? audioOn,
      first_frame_url: nextFirst,
      last_frame_url: nextLast,
    };
    delete nextParams.draft_task_id;
    if (nextMode === 'edit' || nextMode === 'extend') {
      nextParams.omni_reference_task_type = nextMode;
    } else {
      delete nextParams.omni_reference_task_type;
    }
    if (modelCaps.supportsMov) {
      nextParams.output_format = nextIsDraft ? 'mp4' : nextOutFmt;
    } else {
      delete nextParams.output_format;
    }
    if (modelCaps.supportsWebSearch && !hasAnyMediaRef && nextWebSearch) {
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
    setResolution(nextRes);
    syncVideoParams({ resolution: nextRes });
  };

  const handleSelectDuration = (nextDur: number) => {
    setDuration(nextDur);
    syncVideoParams({ duration: nextDur });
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

    const storeNodes = useCanvasStore.getState().nodes;
    for (const r of upstreamRefs) {
      const isKeyframeSlot = r.slot === 'first_frame' || r.slot === 'last_frame';
      if (r.modality === 'image') {
        const u = (r.url || r.thumb || '').trim();
        if (u) imgUrls.add(u);
        else imgPendingCount += 1;
      } else if (r.modality === 'video') {
        if (isKeyframeSlot) {
          const srcNode = storeNodes.find((n) => n.id === r.nodeId);
          const lastFrameUrl =
            srcNode && srcNode.type === 'mediaNode'
              ? (srcNode.data.output?.last_frame_url || '').trim()
              : '';
          const u = (lastFrameUrl || r.thumb || r.url || '').trim();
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

    return {
      images: imgUrls.size + imgPendingCount,
      videos: vidUrls.size + vidPendingCount,
      audios: audUrls.size + audPendingCount,
    };
  };

  const handleSelectModel = (modelId: string) => {
    setModelMenuOpen(false);
    const refCounts = getEffectiveVideoRefCounts();
    const refBlock = getVideoModelRefBlockReason(modelId, refCounts);
    if (refBlock) {
      showToast(`无法切换模型：${refBlock}`, 'warning');
      return;
    }

    const nextCaps = getVideoModelCapabilities(modelId);
    const clampedRes = clampVideoResolutionForModel(resolution, modelId, '720p');
    const clampedDur = clampVideoDurationForModel(duration, modelId);
    const nextIsDraft = nextCaps.supportsDraft && clampedRes === '480p';
    const nextOutFmt: 'mp4' | 'mov' = nextCaps.supportsMov && !nextIsDraft ? outputFormat : 'mp4';
    const nextWebSearch = nextCaps.supportsWebSearch && !hasAnyMediaRef ? webSearchOn : false;
    const nextMode: VideoMode =
      !nextCaps.supportsEditExtend && (videoMode === 'edit' || videoMode === 'extend')
        ? 'reference'
        : videoMode;

    const notices: string[] = [];
    if (clampedRes !== resolution) {
      notices.push(`清晰度已调整为 ${clampedRes === '4k' ? '4K' : clampedRes}`);
    }
    if (clampedDur !== duration) {
      notices.push(`时长已调整为 ${clampedDur === -1 ? '自适应' : `${clampedDur}s`}`);
    }
    if (!nextCaps.supportsDraft && Boolean(data.params?.is_draft)) {
      notices.push('已关闭样片 draft 模式');
    }
    if (nextOutFmt !== outputFormat) {
      notices.push('封装格式已切回 MP4');
    }
    if (nextMode !== videoMode) {
      notices.push('生成方式已切回多参考');
    }

    setSelectedModel(modelId);
    if (clampedRes !== resolution) setResolution(clampedRes);
    if (clampedDur !== duration) setDuration(clampedDur);
    if (nextOutFmt !== outputFormat) setOutputFormat(nextOutFmt);
    if (nextWebSearch !== webSearchOn) setWebSearchOn(nextWebSearch);
    if (nextMode !== videoMode) setVideoMode(nextMode);

    const nextParams: Record<string, unknown> = {
      ...(data.params ?? {}),
      video_mode: nextMode,
      resolution: clampedRes,
      is_draft: nextIsDraft,
      duration: clampedDur,
    };
    if (!nextCaps.supportsDraft) {
      delete nextParams.draft_task_id;
    }
    if (nextCaps.supportsMov) {
      nextParams.output_format = nextOutFmt;
    } else {
      delete nextParams.output_format;
    }
    if (nextWebSearch) {
      nextParams.web_search = true;
    } else {
      delete nextParams.web_search;
    }
    if (nextMode === 'edit' || nextMode === 'extend') {
      nextParams.omni_reference_task_type = nextMode;
    } else {
      delete nextParams.omni_reference_task_type;
    }

    updateNodeData(id, {
      model: modelId,
      params: nextParams,
    });
    if (notices.length > 0) {
      const targetMeta = VIDEO_MODELS.find((m) => m.id === modelId);
      showToast(`已切换至 ${targetMeta?.label ?? modelId}：${notices.join('，')}`, 'info');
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
    if (!canEditActiveCanvas || data.locked || lockedByAgent) return;
    stopDictation({ discardPending: true });
    const promptToRun = localPrompt.trim() || (data.prompt ?? '').trim();
    if (!promptToRun || isBusy) return;

    const refCounts = getEffectiveVideoRefCounts();
    const refBlock = getVideoModelRefBlockReason(selectedModel, refCounts);
    if (refBlock) {
      showToast(refBlock, 'warning');
      return;
    }

    const effectiveRes = clampVideoResolutionForModel(
      overrideResolution ?? resolution,
      selectedModel,
      '720p',
    );
    const effectiveIsDraft = modelCaps.supportsDraft && effectiveRes === '480p';
    const effectiveDur = clampVideoDurationForModel(duration, selectedModel);
    const cleanParams: Record<string, unknown> = {
      ...(data.params ?? {}),
      video_mode: videoMode,
      ratio,
      resolution: effectiveRes,
      is_draft: effectiveIsDraft,
      duration: effectiveDur,
      generate_audio: audioOn,
      is_uploaded: false,
    };
    if (videoMode === 'first_last') {
      if (firstFrame?.url) cleanParams.first_frame_url = firstFrame.url;
      else delete cleanParams.first_frame_url;
      if (lastFrame?.url) cleanParams.last_frame_url = lastFrame.url;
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
        showToast('已扩写润色镜头提示词，可点击「撤回」恢复原文', 'success');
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
    : `${realOutputResolution || resolution} · ${
        realDurationLabel || (duration === -1 ? '自适应' : `${Math.max(1, Math.round(duration))}s`)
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
            v{v.version} · {v.resolution || '720p'}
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
        leftItems={
          isSeedance20Model(selectedModel)
            ? VIDEO_SEEDANCE20_LEFT_CONTEXT_ITEMS
            : VIDEO_LEFT_CONTEXT_ITEMS
        }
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
            } else if (canEditActiveCanvas && !data.locked && !lockedByAgent && !isBusy) {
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
              className="nodrag absolute inset-x-2 bottom-2 z-20 flex items-center justify-between gap-2 rounded-[8px] border border-danger/35 bg-elevated/95 px-2.5 py-1.5 text-[11px] text-danger shadow-lm-sm"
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
          style={toolbarClampX !== 0 ? { transform: `translateX(${toolbarClampX}px)` } : undefined}
          onPointerDown={(e) => e.stopPropagation()}
          onClick={(e) => e.stopPropagation()}
          className={`flex w-[min(520px,calc(var(--lumen-stage-w,100vw)-88px))] flex-col justify-between rounded-[12px] border border-line-strong bg-elevated p-3 text-fg shadow-lm-lg transition-[opacity,translate] ${
            bottomComposerPresence.active
              ? 'translate-y-0 opacity-100 duration-180'
              : 'pointer-events-none -translate-y-1.5 opacity-0 duration-120'
          }`}
        >
          <div>
            {videoMode === 'first_last' ? (
              <div className="mb-2.5 flex items-center">
                <div className="inline-flex items-center gap-1.5 rounded-[8px] border border-line bg-control/70 p-1">
                  <KeyframeSlotPill
                    slotLabel="首帧"
                    frame={firstFrame}
                    onPick={() => handleStartFramePick('first')}
                    onClear={() => handleSetFrame('first', null)}
                  />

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
                </div>
              </div>
            ) : (
              <NodeUpstreamRefStrip
                upstreamRefs={upstreamRefs}
                allowVideoThumb
                indexBadgeModalities={videoIndexBadgeModalities}
                onAddRefClick={() => {
                  setModelMenuOpen(false);
                  setSettingsMenuOpen(false);
                  startRefPickSession({
                    targetNodeId: id,
                    targetTitle: data.title || 'Video',
                    allowedModalities: ALLOWED_VIDEO_REF_MODALITIES,
                    initialSelectedIds: upstreamRefs
                      .filter((u) => ALLOWED_VIDEO_REF_MODALITIES.includes(u.modality))
                      .map((u) => u.nodeId),
                  });
                }}
                addButtonTitle="在画布中多选文本/图片/视频/音频节点作为参考"
                countLabel={upstreamRefs.length > 0 ? `参考 ${upstreamRefs.length} 项` : null}
              />
            )}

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
                rows={3}
                placeholder="输入运镜与动作描述，输入 @ 引用角色或节点"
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
                    className="lumen-anim-popover-up-left absolute bottom-full left-0 mb-1.5 w-[276px] rounded-[12px] border border-line-strong bg-elevated p-1.5 shadow-lm-lg"
                  >
                    {VIDEO_MODELS.map((m) => {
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
                    {isRatioLockedByMode ? '自动对齐输入' : formatVideoRatioLabel(ratio)} ·{' '}
                    {resolution === '4k' ? '4K' : resolution} ·{' '}
                    {isDurationLockedByMode
                      ? '自动对齐'
                      : duration === -1
                        ? '自适应'
                        : `${duration}s`}
                  </span>
                  {audioOn ? (
                    <Volume2 className="h-3.5 w-3.5 shrink-0" strokeWidth={1.75} />
                  ) : (
                    <VolumeX className="h-3.5 w-3.5 shrink-0 opacity-60" strokeWidth={1.75} />
                  )}
                </Chip>

                {settingsMenuOpen && (
                  <div
                    style={{ zIndex: LAYERS.INLINE_POPOVER }}
                    className="lumen-anim-popover-up-left absolute bottom-full left-0 mb-1.5 max-h-[min(420px,calc(var(--lumen-stage-h,100vh)-180px))] w-[356px] max-w-[calc(var(--lumen-stage-w,100vw)-112px)] space-y-3 overflow-y-auto overscroll-contain rounded-[12px] border border-line-strong bg-elevated p-3.5 text-fg shadow-lm-lg"
                  >
                    <div>
                      <div className="mb-1.5 flex items-center justify-between text-[11px] font-medium text-fg-muted">
                        <span>生成方式</span>
                        <span
                          title="多参考模式支持同时引用上游图片、视频、音频和文本（左侧接入视频节点即可显示视频编辑/延长）"
                          className="inline-flex items-center gap-1 text-fg-faint"
                        >
                          <Info className="h-3 w-3" strokeWidth={1.75} />
                          <span>{hasUpstreamVideo ? '支持编辑/延长' : '多模态参考'}</span>
                        </span>
                      </div>
                      <SegmentedControl
                        size="sm"
                        fullWidth
                        value={
                          videoModeOptions.some((o) => o.value === videoMode)
                            ? videoMode
                            : 'reference'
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
                        className={`grid grid-cols-7 gap-1 ${
                          isRatioLockedByMode ? 'opacity-50' : ''
                        }`}
                      >
                        {VIDEO_RATIO_SPECS.map((sp) => {
                          const isAct = isRatioLockedByMode
                            ? sp.ratio === 'adaptive'
                            : ratio === sp.ratio;
                          return (
                            <button
                              key={sp.ratio}
                              type="button"
                              disabled={isRatioLockedByMode}
                              title={
                                isRatioLockedByMode
                                  ? 'Seedance 2.5 首尾帧 / 编辑 / 延长模式自动沿用输入画幅'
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
                              <MiniRatioFrame iconW={sp.iconW} iconH={sp.iconH} active={isAct} />
                              <span className="text-[10px] font-medium tabular-nums">
                                {sp.label}
                              </span>
                            </button>
                          );
                        })}
                      </div>
                    </div>

                    <div>
                      <div className="mb-1.5 text-[11px] font-medium text-fg-muted">清晰度</div>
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
                        <span>
                          生成时长
                          <span className="ml-1 text-[10px] text-fg-faint">
                            （{modelCaps.minDuration} ~ {modelCaps.maxDuration}s）
                          </span>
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
                      <div className={`space-y-2 ${isDurationLockedByMode ? 'opacity-50' : ''}`}>
                        <div
                          className={`grid gap-0.5 rounded-[8px] border border-line bg-control p-0.5 ${
                            durationPresets.length === 7 ? 'grid-cols-8' : 'grid-cols-9'
                          }`}
                        >
                          <button
                            type="button"
                            disabled={isDurationLockedByMode}
                            onClick={() => handleSelectDuration(-1)}
                            title={
                              isDurationLockedByMode
                                ? 'Seedance 2.5 视频编辑模式自动保持与原视频一致的时长'
                                : '由模型根据脚本与参考素材自动决定时长'
                            }
                            className={`h-6 rounded-[6px] text-[10px] font-medium transition-colors ${
                              isDurationLockedByMode ? 'cursor-not-allowed' : 'cursor-pointer'
                            } ${
                              isDurationLockedByMode || duration === -1
                                ? 'bg-panel text-fg ring-1 ring-line-strong shadow-lm-sm dark:bg-elevated'
                                : 'text-fg-muted hover:text-fg'
                            }`}
                          >
                            自适应
                          </button>
                          {durationPresets.map((sec) => {
                            const isAct = !isDurationLockedByMode && duration === sec;
                            return (
                              <button
                                key={sec}
                                type="button"
                                disabled={isDurationLockedByMode}
                                onClick={() => handleSelectDuration(sec)}
                                className={`h-6 rounded-[6px] text-[11px] font-medium tabular-nums transition-colors ${
                                  isDurationLockedByMode ? 'cursor-not-allowed' : 'cursor-pointer'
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
                        <input
                          type="range"
                          min={modelCaps.minDuration}
                          max={modelCaps.maxDuration}
                          step={1}
                          disabled={isDurationLockedByMode}
                          value={
                            duration === -1
                              ? Math.min(modelCaps.maxDuration, Math.max(modelCaps.minDuration, 5))
                              : clampVideoDurationForModel(duration, selectedModel)
                          }
                          onChange={(e) => handleSelectDuration(Number(e.target.value))}
                          aria-label="视频生成时长"
                          className={`h-1.5 w-full accent-[var(--lm-cta)] ${
                            isDurationLockedByMode ? 'cursor-not-allowed' : 'cursor-pointer'
                          }`}
                        />
                      </div>
                    </div>

                    <div className="flex items-center justify-between gap-3 rounded-[8px] border border-line bg-control/60 px-2.5 py-2">
                      <span className="text-[12px] font-medium text-fg">同步生成音频</span>
                      <Switch
                        size="sm"
                        checked={audioOn}
                        onChange={handleSelectAudio}
                        ariaLabel="同步生成音频"
                      />
                    </div>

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
                              modelCaps.supportsMov && !isDraft480p && outputFormat === 'mov'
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
                                  onChange={(v) => handleSelectOutputFormat(v as 'mp4' | 'mov')}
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
                                    <Globe className="h-3 w-3 shrink-0 text-fg-muted" strokeWidth={1.75} />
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
            </div>

            <NodeComposerVoiceSendControls
              dictating={dictating}
              onToggleDictation={toggleDictation}
              isBusy={isBusy}
              hasPrompt={Boolean(localPrompt.trim() || (data.prompt ?? '').trim())}
              sendTitle="生成视频 (Enter)"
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

export const VideoMediaNode = memo(VideoMediaNodeComponent);
