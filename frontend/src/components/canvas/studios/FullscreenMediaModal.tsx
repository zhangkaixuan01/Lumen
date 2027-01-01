import { duplicateLabel } from '@/lib/nodeIdentity';
import { requestVersionChange } from '@/store/versionReview';
import { studioSourceKey } from './studioSource';
import { mediaExtension } from '@/lib/mediaFileRules';
import { activeMediaVersion, uniqueMediaVersion, versionLineage, versionOutput } from '@/lib/mediaNodeRules';
import { capturedFrameLabels, formatMediaTime } from '@/lib/mediaLabels';
import { connectDerivedProvenanceEdge, submitStudioNode, markStudioResultDone, useStudioOperation } from './studioActions';
import {
  type PointerEvent as ReactPointerEvent,
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from 'react';
import { createPortal } from 'react-dom';
import {
  ArrowLeft,
  ArrowLeftRight,
  ArrowRight,
  ArrowUp,
  AudioLines,
  Camera,
  Captions,
  Check,
  Clapperboard,
  Columns2,
  Copy,
  Crop,
  Download,
  ExternalLink,
  Eye,
  Grid,
  Layers,
  Loader2,
  Pause,
  Play,
  RotateCcw,
  RotateCw,
  Scissors,
  Sparkles,
  Sun,
  Volume2,
  VolumeX,
  Wand2,
  X,
} from 'lucide-react';
import { saveFullscreenText } from './saveFullscreenText';
import { FullscreenTextEditor } from '@/components/canvas/nodes/RichMarkdown';
import { getModalityIcon } from '@/components/canvas/nodes/shared/nodeConstants';
import {
  Badge,
  Button,
  Chip,
  IconButton,
  Input,
  Kbd,
  SegmentedControl,
  type SegmentedOption,
} from '@/components/ui';
import {
  isAgentProviderConfigured,
  isVolcengineAgentModel,
} from '@/config/agentPreferences';
import { useDialogFocus } from '@/hooks/useDialogFocus';
import { useEscapeLayer } from '@/hooks/useEscapeLayer';
import { downloadMediaFile } from '@/api/library';
import {
  triggerReceptionRun,
  uploadAssetFile,
} from '@/lib/api';
import { resolveActiveCanvasUploadSpace } from '@/lib/canvasUpload';
import { LAYERS } from '@/lib/layers';
import { useCopy } from '@/lib/localeText';
import { captureVideoFrameToFile } from '@/lib/mediaTools';
import { placeImageCopy } from './imageCopy';
import { revisionDetails, staleTimelineNotice } from '@/lib/mediaFacts';
import { ImageProof } from './ImageProof';
import { useAudioPlaybackStore } from '@/store/useAudioPlaybackStore';
import {
  useCanvasStore,
} from '@/store/useCanvasStore';
import { usePreferencesStore } from '@/store/usePreferencesStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import type { LumenMediaNode, LumenNode, NodeVersionItem } from '@/types/canvas';

const EMPTY_NODES: LumenNode[] = [];
const EMPTY_VERSIONS: NodeVersionItem[] = [];
const VIDEO_PLAYBACK_RATES = [0.75, 1, 1.25, 1.5, 2] as const;
type VideoPlaybackRate = (typeof VIDEO_PLAYBACK_RATES)[number];

type ImageCompareViewMode = 'slider' | 'side_by_side';
type LoupeViewMode = 'single' | 'slider' | 'side_by_side';

function resolveVersionUrl(ver?: NodeVersionItem | null, fallbackUrl = ''): string {
  return ver?.url || ver?.thumbnail_url || fallbackUrl;
}

function isVideoResource(url: string, mime?: string): boolean {
  return (
    Boolean(url) &&
    (Boolean(mime?.startsWith('video/')) ||
      /^blob:/i.test(url) ||
      /\.(mp4|mov|webm|m4v)(\?|$)/i.test(url))
  );
}

export function FullscreenMediaModal() {
  const copy = useCopy();
  const beginOperation = useStudioOperation('fullscreenNodeId');
  const fullscreenNodeId = useRuntimeStore((s) => s.fullscreenNodeId);
  const fullscreenStartEdit = useRuntimeStore((s) => s.fullscreenStartEdit);
  const openFullscreenNode = useRuntimeStore((s) => s.openFullscreenNode);
  const openImageStudio = useRuntimeStore((s) => s.openImageStudio);
  const openVideoStudio = useRuntimeStore((s) => s.openVideoStudio);
  const openAudioStudio = useRuntimeStore((s) => s.openAudioStudio);
  const openStoryboardPlayer = useRuntimeStore((s) => s.openStoryboardPlayer);
  const setNodeRuntime = useRuntimeStore((s) => s.setNodeRuntime);
  const setComposerBanner = useRuntimeStore((s) => s.setComposerBanner);
  const showToast = useRuntimeStore((s) => s.showToast);

  const activeCanvasId = useCanvasStore((s) => s.activeCanvasId);
  const canWriteCanvas = useCanvasStore((s) => s.canEditActiveCanvas);
  const previewVersion = useRuntimeStore((s) => s.fullscreenPreviewVersion);
  const nodes = useCanvasStore((s) => (fullscreenNodeId ? s.nodes : EMPTY_NODES));
  const addNode = useCanvasStore((s) => s.addNode);
  const splitVersionToNewNode = useCanvasStore((s) => s.splitVersionToNewNode);
  const branchDownstreamNode = useCanvasStore((s) => s.branchDownstreamNode);

  const loupeRootRef = useRef<HTMLDivElement | null>(null);
  const audioRef = useRef<HTMLAudioElement | null>(null);
  const mainVideoRef = useRef<HTMLVideoElement | null>(null);
  const sliderBoxRef = useRef<HTMLDivElement | null>(null);
  const leftVideoRef = useRef<HTMLVideoElement | null>(null);
  const rightVideoRef = useRef<HTMLVideoElement | null>(null);
  const comparingPrevRef = useRef(false);
  const pendingSeekRestoreRef = useRef<{ time: number; resumePlay: boolean } | null>(null);

  const [editMode, setEditMode] = useState(false);
  const [comparingPrev, setComparingPrev] = useState(false);
  const [followUpText, setFollowUpText] = useState('');
  const [sendingFollowUp, setSendingFollowUp] = useState(false);
  const [downloading, setDownloading] = useState(false);
  const [copied, setCopied] = useState(false);

  // Persistent Custom Video Transport Bar state
  const [vidPlaying, setVidPlaying] = useState(false);
  const [vidCurrentTime, setVidCurrentTime] = useState(0);
  const [vidDuration, setVidDuration] = useState(0);
  const [vidMuted, setVidMuted] = useState(false);
  const [vidVolume, setVidVolume] = useState(1);
  const [vidRate, setVidRate] = useState<VideoPlaybackRate>(1);
  const [capturingFrame, setCapturingFrame] = useState(false);

  // Multi-version Compare Mode state
  const [compareOpen, setCompareOpen] = useState(false);
  const [imageCompareMode, setImageCompareMode] = useState<ImageCompareViewMode>('slider');
  const [leftVerNum, setLeftVerNum] = useState<number>(1);
  const [rightVerNum, setRightVerNum] = useState<number>(2);
  const [sliderPct, setSliderPct] = useState<number>(50);
  const [draggingSlider, setDraggingSlider] = useState(false);
  const [syncVideoPlaying, setSyncVideoPlaying] = useState(false);

  const nodeLockedByAgent = useRuntimeStore((s) =>
    fullscreenNodeId ? Boolean(s.nodeRuntime[fullscreenNodeId]?.lockedByAgent) : false,
  );

  const rawTargetNode = fullscreenNodeId
    ? nodes.find((n) => n.id === fullscreenNodeId)
    : undefined;
  const source = rawTargetNode?.type === 'mediaNode' ? rawTargetNode : null;
  const primaryVersion = activeMediaVersion(source?.data.output)?.version ?? source?.data.output?.active_version;
  const node = useMemo<LumenMediaNode | null>(() => {
    if (!source || previewVersion == null) return source;
    const item = uniqueMediaVersion(source.data.output, previewVersion);
    if (!item) return null;
    return { ...source, data: {
      ...source.data, prompt: item.prompt ?? '', output: versionOutput(item, source.data.output),
    } };
  }, [source, previewVersion]);
  useEffect(() => {
    if (source && previewVersion != null && !node) {
      openFullscreenNode(null);
      showToast('预览版本已不可用，请重新选择', 'warning');
    }
  }, [node, source, previewVersion, openFullscreenNode, showToast]);
  const canPromote = canWriteCanvas && !node?.data.locked && !nodeLockedByAgent;
  const canEditPrimary = canPromote && previewVersion == null;
  const canEditActiveCanvas = canEditPrimary && !comparingPrev &&
    !(compareOpen && (source?.data.output?.versions?.length ?? 0) > 1);

  const loupeMediaNodes = useMemo(
    () =>
      nodes.filter(
        (n): n is LumenMediaNode =>
          n.type === 'mediaNode' &&
          !n.hidden &&
          n.data.modality !== 'text' &&
          Boolean(n.data.output?.url || n.data.output?.thumbnail_url),
      ),
    [nodes],
  );

  const currentIdx = node ? loupeMediaNodes.findIndex((n) => n.id === node.id) : -1;
  const isMediaLoupeOpen = Boolean(node && node.data.modality !== 'text');
  useDialogFocus(loupeRootRef, isMediaLoupeOpen);
  const isModalOpen = Boolean(fullscreenNodeId && node);
  const nodeId = node?.id ?? null;
  const nodeVersions = node?.data.output?.versions ?? EMPTY_VERSIONS;
  const nodeVersionsTrimmed = Boolean(node?.data.output?.versions_trimmed);
  const nodeVersionsCount = node?.data.output?.versions_count ?? 0;
  const historyIncomplete = nodeVersionsTrimmed || nodeVersionsCount > nodeVersions.length;
  const [historyFailed, setHistoryFailed] = useState(false);
  const [historyAttempt, setHistoryAttempt] = useState(0);
  const activeVerObj = activeMediaVersion(node?.data.output);
  const nodeActiveVer = activeVerObj?.version ?? node?.data.output?.active_version ?? nodeVersions.length;

  useEscapeLayer(
    isMediaLoupeOpen,
    () => {
      if (compareOpen) {
        setCompareOpen(false);
        setSyncVideoPlaying(false);
      } else {
        openFullscreenNode(null);
      }
      return true;
    },
    LAYERS.STUDIO,
  );

  useEffect(() => {
    setEditMode(canEditPrimary && fullscreenStartEdit);
  }, [fullscreenNodeId, fullscreenStartEdit, node?.id, canEditPrimary]);

  comparingPrevRef.current = comparingPrev;

  // A same-node source change aborts the capture in useStudioOperation.
  // Its old finally block no longer owns this panel.
  const captureSource = studioSourceKey(source?.data.output);
  useEffect(() => { setCapturingFrame(false); }, [node?.id, captureSource]);

  // Reset compare mode & follow-up state whenever closing or switching target node
  useEffect(() => {
    comparingPrevRef.current = false;
    pendingSeekRestoreRef.current = null;
    setComparingPrev(false);
    setFollowUpText('');
    setVidPlaying(false);
    setVidCurrentTime(0);
    setVidRate(1);
    if (!node) {
      setVidDuration(0);
      setCompareOpen(false);
      setSyncVideoPlaying(false);
      return;
    }
    const fallbackDur = Number(node.data.output?.duration ?? 0);
    setVidDuration(Number.isFinite(fallbackDur) && fallbackDur > 0 ? fallbackDur : 0);
    const vers = node.data.output?.versions ?? [];
    const curAct = node.data.output?.active_version ?? vers.length;
    const prevCandidate =
      vers.find((v) => v.version === curAct - 1) ??
      vers.find((v) => v.version !== curAct) ??
      vers[0];
    setCompareOpen(false);
    setImageCompareMode('slider');
    setSliderPct(50);
    setDraggingSlider(false);
    setSyncVideoPlaying(false);
    setLeftVerNum(prevCandidate?.version ?? 1);
    setRightVerNum(curAct || vers[vers.length - 1]?.version || 1);
  }, [node?.id]);

  // Lazy-load full version history when opening a node whose versions were trimmed at bootstrap
  useEffect(() => {
    setHistoryFailed(false);
    if (!isModalOpen || !nodeId || !historyIncomplete) return;
    let current = true;
    void useCanvasStore.getState().loadNodeVersions(nodeId).catch(() => {
      if (current) setHistoryFailed(true);
    });
    return () => { current = false; };
  }, [isModalOpen, nodeId, historyIncomplete, nodeVersionsCount, nodeVersions.length, historyAttempt]);

  const previewMediaUrl = node
    ? node.data.output?.url || node.data.output?.thumbnail_url || ''
    : '';
  const prevVer =
    nodeVersions.length > 1
      ? nodeVersions.find((v) => v.version === nodeActiveVer - 1) ??
        nodeVersions.find((v) => v.version !== nodeActiveVer) ??
        nodeVersions[0]
      : null;
  const displayUrl = node
    ? (comparingPrev && prevVer
        ? prevVer.url || prevVer.thumbnail_url
        : node.data.output?.url || node.data.output?.thumbnail_url) || ''
    : '';
  const previewActiveVerObj = activeMediaVersion(node?.data.output);
  const previewMediaMime = previewActiveVerObj?.mime_type ?? node?.data.output?.mime_type;
  const willAutoPlayFullscreenMedia = Boolean(
    isModalOpen &&
      node &&
      previewMediaUrl &&
      (node.data.modality === 'audio' ||
        (node.data.modality === 'video' && isVideoResource(previewMediaUrl, previewMediaMime))),
  );

  // Stop canvas-level background audio whenever opening an auto-playing fullscreen audio/video node
  useEffect(() => {
    if (willAutoPlayFullscreenMedia) {
      useAudioPlaybackStore.getState().stop();
    }
  }, [willAutoPlayFullscreenMedia, nodeId]);

  // Sync compare version pair once hydrated version history arrives
  useEffect(() => {
    if (!isModalOpen || !nodeId || nodeVersions.length < 2) return;
    const rightExists = nodeVersions.some((v) => v.version === rightVerNum);
    const resolvedRight = rightExists
      ? rightVerNum
      : nodeActiveVer || nodeVersions[nodeVersions.length - 1]?.version || 1;
    if (resolvedRight !== rightVerNum) {
      setRightVerNum(resolvedRight);
    }
    const leftExists = nodeVersions.some((v) => v.version === leftVerNum);
    if (!leftExists || (!compareOpen && leftVerNum === resolvedRight)) {
      const prevCandidate =
        nodeVersions.find((v) => v.version === resolvedRight - 1) ??
        nodeVersions.find((v) => v.version !== resolvedRight) ??
        nodeVersions[0];
      if (prevCandidate && prevCandidate.version !== leftVerNum) {
        setLeftVerNum(prevCandidate.version);
      }
    }
  }, [isModalOpen, nodeId, nodeVersions, nodeActiveVer, leftVerNum, rightVerNum, compareOpen]);

  useEffect(() => {
    if (!node || !canEditActiveCanvas || node.data.modality !== 'text') return;
    if (node.data.locked || nodeLockedByAgent) return;
    useRuntimeStore.getState().setLocalEditingNodeId(node.id);
    return () => {
      if (useRuntimeStore.getState().localEditingNodeId === node.id) {
        useRuntimeStore.getState().setLocalEditingNodeId(null);
      }
    };
  }, [node, canEditActiveCanvas, nodeLockedByAgent]);

  const applyComparingPrev = useCallback(
    (next: boolean) => {
      if (comparingPrevRef.current === next) return;
      if (next && (!prevVer || compareOpen)) return;
      if (node && node.data.modality === 'video' && !compareOpen && mainVideoRef.current) {
        const curUrl =
          (comparingPrevRef.current && prevVer
            ? prevVer.url || prevVer.thumbnail_url
            : node.data.output?.url || node.data.output?.thumbnail_url) || '';
        const nextUrl =
          (next && prevVer
            ? prevVer.url || prevVer.thumbnail_url
            : node.data.output?.url || node.data.output?.thumbnail_url) || '';
        if (curUrl && nextUrl && curUrl !== nextUrl && pendingSeekRestoreRef.current === null) {
          pendingSeekRestoreRef.current = {
            time: mainVideoRef.current.currentTime || 0,
            resumePlay: !mainVideoRef.current.paused,
          };
        }
      }
      comparingPrevRef.current = next;
      setComparingPrev(next);
    },
    [node, prevVer, compareOpen],
  );

  // Keep mainVideoRef audio & playbackRate synced across version toggles and controls
  useEffect(() => {
    const vid = mainVideoRef.current;
    if (!vid) return;
    vid.muted = vidMuted;
    vid.volume = Math.max(0, Math.min(1, vidVolume));
    try {
      vid.playbackRate = vidRate;
    } catch {
      // ignore before metadata
    }
  }, [vidMuted, vidVolume, vidRate, displayUrl, previewMediaUrl, nodeId]);

  useEffect(() => {
    if (!node || node.data.modality === 'text') return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (
        e.metaKey ||
        e.ctrlKey ||
        e.altKey ||
        e.defaultPrevented ||
        e.isComposing ||
        useRuntimeStore.getState().settingsModalOpen ||
        useRuntimeStore.getState().shortcutsModalOpen
      ) {
        return;
      }
      if (e.target instanceof HTMLElement) {
        if (e.target.closest('[role="menu"], [role="listbox"]')) {
          return;
        }
        const enclosingDialog = e.target.closest('[role="dialog"], [role="alertdialog"]');
        if (enclosingDialog && loupeRootRef.current && enclosingDialog !== loupeRootRef.current) {
          return;
        }
      }
      const isEditableControl = (el: EventTarget | Element | null): boolean =>
        (el instanceof HTMLInputElement &&
          el.type !== 'range' &&
          el.type !== 'button' &&
          el.type !== 'checkbox' &&
          el.type !== 'radio') ||
        el instanceof HTMLTextAreaElement ||
        el instanceof HTMLSelectElement ||
        (el instanceof HTMLElement && el.isContentEditable);
      const isTextControl =
        isEditableControl(e.target) ||
        (typeof document !== 'undefined' && isEditableControl(document.activeElement));
      if (isTextControl) {
        return;
      }
      if ((e.key === ' ' || e.code === 'Space') && node.data.modality === 'video') {
        e.preventDefault();
        e.stopPropagation();
        if (e.repeat) return;
        if (compareOpen) {
          const lv = leftVideoRef.current;
          const rv = rightVideoRef.current;
          if (lv || rv) {
            const playing = Boolean((lv && !lv.paused) || (rv && !rv.paused));
            if (playing) {
              lv?.pause();
              rv?.pause();
              setSyncVideoPlaying(false);
            } else {
              useAudioPlaybackStore.getState().stop();
              void lv?.play().catch(() => {});
              void rv?.play().catch(() => {});
              setSyncVideoPlaying(true);
            }
          }
        } else {
          const vid = mainVideoRef.current;
          if (vid) {
            if (vid.paused) {
              useAudioPlaybackStore.getState().stop();
              void vid.play().catch(() => {});
            } else {
              vid.pause();
            }
          }
        }
        return;
      }
      if (e.key === '\\') {
        if (!e.repeat) {
          applyComparingPrev(true);
        }
        return;
      }
      if (e.target instanceof HTMLInputElement || e.target instanceof HTMLMediaElement) {
        return;
      }
      if (
        e.key === 'ArrowLeft' &&
        currentIdx >= 0 &&
        loupeMediaNodes.length > 1 &&
        !compareOpen
      ) {
        const prev =
          loupeMediaNodes[(currentIdx - 1 + loupeMediaNodes.length) % loupeMediaNodes.length];
        openFullscreenNode(prev.id, false);
      } else if (
        e.key === 'ArrowRight' &&
        currentIdx >= 0 &&
        loupeMediaNodes.length > 1 &&
        !compareOpen
      ) {
        const next = loupeMediaNodes[(currentIdx + 1) % loupeMediaNodes.length];
        openFullscreenNode(next.id, false);
      } else if (e.key.toLowerCase() === 'e' && canEditActiveCanvas) {
        setEditMode((v) => !v);
      }
    };
    const onKeyUp = (e: KeyboardEvent) => {
      if (e.key === '\\') applyComparingPrev(false);
    };
    const onWindowBlur = () => {
      applyComparingPrev(false);
    };
    window.addEventListener('keydown', onKeyDown, true);
    window.addEventListener('keyup', onKeyUp);
    window.addEventListener('blur', onWindowBlur);
    return () => {
      window.removeEventListener('keydown', onKeyDown, true);
      window.removeEventListener('keyup', onKeyUp);
      window.removeEventListener('blur', onWindowBlur);
    };
  }, [
    node,
    loupeMediaNodes,
    currentIdx,
    openFullscreenNode,
    canEditActiveCanvas,
    compareOpen,
    applyComparingPrev,
  ]);

  if (!node) return null;

  if (node.data.modality === 'text') {
    const isNodeLocked = Boolean(
      node.data.locked ||
        nodeLockedByAgent ||
        useRuntimeStore.getState().nodeRuntime[node.id]?.lockedByAgent,
    );
    const isTextReadOnly = !canEditActiveCanvas || isNodeLocked;
    const lineage = versionLineage(activeVerObj ?? node.data.output, nodes);
    return (
      <FullscreenTextEditor
        key={node.id + ':' + (previewVersion ?? 'edit')}
        versionActions={(lineage || previewVersion != null) && (
          <div className="flex min-w-0 flex-wrap items-center gap-2 text-xs text-fg-muted">
            {lineage && <span className="max-w-[300px] truncate" title={lineage}>{lineage}</span>}
            {previewVersion != null && <span>只读预览 v{previewVersion}</span>}
            {previewVersion != null && canPromote && previewVersion !== primaryVersion && (
              <Chip onClick={() => requestVersionChange(node.id, previewVersion, 'fullscreen')}>将 v{previewVersion} 设为主版</Chip>
            )}
            {previewVersion != null && activeVerObj && canWriteCanvas && (
              <Chip onClick={() => {
                if (splitVersionToNewNode(node.id, activeVerObj)) openFullscreenNode(null);
              }}>另存 v{previewVersion} 为新节点</Chip>
            )}
          </div>
        )}
        initialMarkdown={node.data.output?.text ?? ''}
        readOnly={isTextReadOnly}
        version={node.data.output?.active_version}
        versionId={node.data.output?.active_version_id}
        onSave={async (markdown, baseline) => saveFullscreenText(node.id, markdown, baseline)}
        onClose={() => {
          if (useRuntimeStore.getState().fullscreenNodeId === node.id) openFullscreenNode(null);
        }}
      />
    );
  }

  if (typeof document === 'undefined') return null;

  const versions = node.data.output?.versions ?? [];
  const activeVerNum = nodeActiveVer;

  const canCompareVersions =
    versions.length >= 2 && (node.data.modality === 'image' || node.data.modality === 'video');
  // A compact bootstrap may carry only the active version of a multi-version node.
  const awaitingPair = historyIncomplete && !canCompareVersions;
  const isComparing = compareOpen && canCompareVersions;

  const leftVerObj =
    versions.find((v) => v.version === leftVerNum) ?? prevVer ?? versions[0] ?? null;
  const rightVerObj =
    versions.find((v) => v.version === rightVerNum) ??
    activeVerObj ??
    versions[versions.length - 1] ??
    null;

  const displayedVersion = isComparing ? rightVerObj : comparingPrev && prevVer ? prevVer : activeVerObj;
  const lineage = versionLineage(displayedVersion ?? node.data.output, nodes);
  const rendered = displayedVersion?.rendered_revision;
  const receipt = node.data.modality === 'video' && typeof rendered === 'number' && Number.isInteger(rendered) && rendered >= 0
    ? staleTimelineNotice(displayedVersion, node.data.timelineSpec?.revision) || '成片 r' + rendered
    : revisionDetails(displayedVersion ?? node.data.output);
  const displayedPrompt = isComparing || comparingPrev ? displayedVersion?.prompt ?? '' : node.data.prompt;
  const fallbackMediaUrl = node.data.output?.url || node.data.output?.thumbnail_url || '';
  const leftUrl = resolveVersionUrl(leftVerObj, fallbackMediaUrl);
  const rightUrl = resolveVersionUrl(rightVerObj, fallbackMediaUrl);

  const activeMeta =
    comparingPrev && prevVer
      ? prevVer
      : activeVerObj
        ? {
            ...node.data.output,
            ...activeVerObj,
            mime_type: activeVerObj.mime_type ?? node.data.output?.mime_type,
          }
        : node.data.output;

  const isRealVideo =
    node.data.modality === 'video' && isVideoResource(displayUrl, activeMeta?.mime_type);

  const rawTimelineSpec =
    (node.data.timelineSpec && typeof node.data.timelineSpec === 'object'
      ? node.data.timelineSpec
      : null) ??
    (node.data.params?.timeline_spec && typeof node.data.params.timeline_spec === 'object'
      ? (node.data.params.timeline_spec as Record<string, unknown>)
      : null) ??
    ((node.data.output as Record<string, unknown> | undefined)?.timeline_spec &&
    typeof (node.data.output as Record<string, unknown>).timeline_spec === 'object'
      ? ((node.data.output as Record<string, unknown>).timeline_spec as Record<string, unknown>)
      : null);
  const hasTimelineSpec =
    node.data.modality === 'video' &&
    Boolean(rawTimelineSpec && Array.isArray(rawTimelineSpec.video_clips));

  const handleDownloadMedia = async () => {
    const downloadUrl = isComparing ? resolveVersionUrl(rightVerObj) : displayUrl;
    if (!downloadUrl || downloading) return;
    const ext = mediaExtension(node.data.modality, downloadUrl, displayedVersion?.mime_type ?? activeMeta?.mime_type);
    const verNum = displayedVersion?.version ?? activeVerNum ?? 1;
    const baseName = `${node.data.title || node.data.modality}_v${verNum}`.replace(
      /[\\/:*?"<>|]+/g,
      '_',
    );
    const filename = baseName.toLowerCase().endsWith(`.${ext}`) ? baseName : `${baseName}.${ext}`;
    setDownloading(true);
    try {
      await downloadMediaFile(downloadUrl, filename, {
        assetId: isComparing || comparingPrev || previewVersion != null ? displayedVersion?.asset_id : node.data.output?.asset_id,
        canvasId: activeCanvasId,
        nodeId: node.id,
      });
    } catch (err) {
      showToast(err instanceof Error ? err.message : '下载文件失败', 'warning');
    } finally {
      setDownloading(false);
    }
  };

  const activeLoupeViewMode: LoupeViewMode = !isComparing
    ? 'single'
    : node.data.modality === 'video'
      ? 'side_by_side'
      : imageCompareMode;

  const viewModeOptions: SegmentedOption<LoupeViewMode>[] =
    node.data.modality === 'image'
      ? [
          { value: 'single', label: '单画面' },
          { value: 'slider', label: '滑块对比', disabled: awaitingPair },
          { value: 'side_by_side', label: '并排对比', disabled: awaitingPair },
        ]
      : node.data.modality === 'video'
        ? [
            { value: 'single', label: '单画面' },
            { value: 'side_by_side', label: '并排对比', disabled: awaitingPair, icon: <Columns2 className="h-3.5 w-3.5" /> },
          ]
        : [{ value: 'single', label: '单画面' }];

  const handleSelectViewMode = (mode: LoupeViewMode) => {
    if (mode === 'single') {
      leftVideoRef.current?.pause();
      rightVideoRef.current?.pause();
      pendingSeekRestoreRef.current = null;
      setCompareOpen(false);
      setSyncVideoPlaying(false);
      return;
    }
    if (!canCompareVersions) {
      showToast('当前节点仅有 1 个版本，生成新版本后可开启对比视图', 'info');
      return;
    }
    if (!compareOpen) {
      if (mode === 'side_by_side' || node.data.modality === 'video') {
        mainVideoRef.current?.pause();
        setVidPlaying(false);
      }
      comparingPrevRef.current = false;
      pendingSeekRestoreRef.current = null;
      setComparingPrev(false);
      const defaultLeft =
        prevVer?.version ??
        versions.find((v) => v.version !== activeVerNum)?.version ??
        versions[0].version;
      setLeftVerNum(defaultLeft);
      setRightVerNum(activeVerNum || versions[versions.length - 1].version);
      setSliderPct(50);
      setSyncVideoPlaying(false);
      setCompareOpen(true);
    }
    if (node.data.modality === 'image') {
      setImageCompareMode(mode === 'slider' ? 'slider' : 'side_by_side');
    }
  };

  const updateSliderFromPointer = (clientX: number) => {
    const el = sliderBoxRef.current;
    if (!el) return;
    const rect = el.getBoundingClientRect();
    if (rect.width <= 0) return;
    const rawPct = ((clientX - rect.left) / rect.width) * 100;
    setSliderPct(Math.max(0, Math.min(100, rawPct)));
  };

  const handleSliderPointerDown = (e: ReactPointerEvent<HTMLDivElement>) => {
    e.preventDefault();
    try {
      e.currentTarget.setPointerCapture(e.pointerId);
    } catch {
      // ignore pointer capture error
    }
    setDraggingSlider(true);
    updateSliderFromPointer(e.clientX);
  };

  const handleSliderPointerMove = (e: ReactPointerEvent<HTMLDivElement>) => {
    if (!draggingSlider) return;
    updateSliderFromPointer(e.clientX);
  };

  const handleSliderPointerUp = (e: ReactPointerEvent<HTMLDivElement>) => {
    if (!draggingSlider) return;
    try {
      e.currentTarget.releasePointerCapture(e.pointerId);
    } catch {
      // ignore
    }
    setDraggingSlider(false);
  };

  const handleToggleSyncVideoPlay = () => {
    const lv = leftVideoRef.current;
    const rv = rightVideoRef.current;
    if (!lv && !rv) return;
    const currentlyPlaying = Boolean((lv && !lv.paused) || (rv && !rv.paused));
    if (currentlyPlaying) {
      lv?.pause();
      rv?.pause();
      setSyncVideoPlaying(false);
    } else {
      const baseTime = lv?.currentTime ?? 0;
      if (rv) {
        const maxDur = Number.isFinite(rv.duration) && rv.duration > 0 ? rv.duration : Infinity;
        try {
          rv.currentTime = Math.min(baseTime, maxDur);
        } catch {
          // ignore unbuffered seek
        }
      }
      void lv?.play().catch(() => {});
      void rv?.play().catch(() => {});
      setSyncVideoPlaying(true);
    }
  };

  const handleRestartSyncVideos = () => {
    const lv = leftVideoRef.current;
    const rv = rightVideoRef.current;
    if (lv) {
      try {
        lv.currentTime = 0;
      } catch {
        // ignore
      }
      void lv.play().catch(() => {});
    }
    if (rv) {
      try {
        rv.currentTime = 0;
      } catch {
        // ignore
      }
      void rv.play().catch(() => {});
    }
    setSyncVideoPlaying(true);
  };

  const handleToggleMainVideoPlay = () => {
    const vid = mainVideoRef.current;
    if (!vid) return;
    if (vid.paused) {
      useAudioPlaybackStore.getState().stop();
      void vid.play().catch(() => {});
    } else {
      vid.pause();
    }
  };

  const handleCycleVideoRate = () => {
    const curIdx = VIDEO_PLAYBACK_RATES.indexOf(vidRate);
    const nextRate = VIDEO_PLAYBACK_RATES[(curIdx + 1) % VIDEO_PLAYBACK_RATES.length];
    setVidRate(nextRate);
    if (mainVideoRef.current) {
      try {
        mainVideoRef.current.playbackRate = nextRate;
      } catch {
        // ignore
      }
    }
  };

  const handleCaptureCurrentFrameToCanvas = async () => {
    if (!canEditActiveCanvas || !isRealVideo || !displayUrl || capturingFrame) return;
    const originCanvasId = activeCanvasId;
    const { title: frameTitle, filename, label } = capturedFrameLabels(
      node.data.title, 'current', mainVideoRef.current?.currentTime ?? vidCurrentTime,
    );
    setCapturingFrame(true);
    const op = beginOperation(node.id);
    try {
      const file = await captureVideoFrameToFile(
        displayUrl,
        'current',
        filename,
        mainVideoRef.current,
        { canvasId: originCanvasId, nodeId: node.id },
      );
      if (!op.writable()) return;
      const uploaded = await uploadAssetFile(file, { ...resolveActiveCanvasUploadSpace(), operation: '视频抓帧', signal: op.signal });
      if (!op.writable()) return;

      let bmpW = 0;
      let bmpH = 0;
      if (typeof createImageBitmap === 'function') {
        try {
          const bmp = await createImageBitmap(file);
          bmpW = Math.round(bmp.width);
          bmpH = Math.round(bmp.height);
          bmp.close?.();
        } catch {
          // fall back to video element / node output dimensions
        }
      }
      const vidW = Math.round(mainVideoRef.current?.videoWidth || 0);
      const vidH = Math.round(mainVideoRef.current?.videoHeight || 0);
      const upW =
        typeof uploaded.width === 'number' && Number.isFinite(uploaded.width) && uploaded.width > 0
          ? Math.round(uploaded.width)
          : 0;
      const upH =
        typeof uploaded.height === 'number' &&
        Number.isFinite(uploaded.height) &&
        uploaded.height > 0
          ? Math.round(uploaded.height)
          : 0;
      const frameW = upW || bmpW || vidW || Number(node.data.output?.width) || 0;
      const frameH = upH || bmpH || vidH || Number(node.data.output?.height) || 0;
      let ratio: string | null = null;
      if (frameW > 0 && frameH > 0) {
        const ar = frameW / frameH;
        const candidates: ReadonlyArray<readonly [string, number]> = [
          ['16:9', 16 / 9],
          ['9:16', 9 / 16],
          ['1:1', 1],
          ['4:3', 4 / 3],
          ['3:4', 3 / 4],
          ['21:9', 21 / 9],
        ];
        let best = '16:9';
        let bestDist = Number.POSITIVE_INFINITY;
        for (const [lbl, targetAr] of candidates) {
          const dist = Math.abs(Math.log(ar / targetAr));
          if (dist < bestDist) {
            bestDist = dist;
            best = lbl;
          }
        }
        ratio = best;
      } else if (typeof node.data.output?.ratio === 'string' && node.data.output.ratio.trim()) {
        ratio = node.data.output.ratio.trim();
      }

      const curNodes = useCanvasStore.getState().nodes;
      const latestSrc = curNodes.find((n) => n.id === node.id) ?? node;
      const srcW =
        latestSrc.measured?.width ??
        (latestSrc.type === 'mediaNode' ? (latestSrc.data.cardWidth ?? 336) : 336);
      const placement = placeImageCopy(curNodes, node,
        { x: latestSrc.position.x + srcW + 64, y: latestSrc.position.y },
        file, uploaded, frameW, frameH, ratio, frameTitle, `来自视频「${node.data.title}」的${label}`, label);
      if (!op.writable()) return;
      const newId = addNode('image', placement.position, placement.patch);
      if (!newId) throw new Error('未能创建抓拍节点，请核对画布编辑权限');
      await connectDerivedProvenanceEdge(node.id, newId);
      if (!op.current()) return;
      if (!markStudioResultDone(newId)) return;
      useRuntimeStore.getState().pulseFlashingNodes([newId]);
      useRuntimeStore.getState().pulseHighlightNode(newId);
      showToast('已抓拍当前帧到画布', 'success');
    } catch (err) {
      if (!op.current()) return;
      const msg = err instanceof Error ? err.message : '抓拍当前帧失败';
      showToast(msg, 'warning');
      setComposerBanner({ kind: 'error', text: msg });
    } finally {
      if (op.ownsPanel()) setCapturingFrame(false);
    }
  };

  const handleSetMainVersion = (verNum: number) => {
    if (!canPromote || verNum === primaryVersion) return;
    pendingSeekRestoreRef.current = null;
    requestVersionChange(node.id, verNum, 'fullscreen');
  };

  const handleApplyToCanvas = () => {
    if (displayedVersion && splitVersionToNewNode(node.id, displayedVersion)) {
      openFullscreenNode(null);
      setComposerBanner({ kind: 'delivered', agentText: '已另存为独立节点' });
    }
  };

  const handleVideoPackage = () => {
    const newId = branchDownstreamNode(node.id, 'video');
    if (!newId) return;
    const packPrompt = `${node.data.prompt || node.data.title} · [动态标题与节奏字幕包装]`;
    setNodeRuntime(newId, { status: 'generating', progress: 0, message: 'Agent 正在包装字幕...' });
    openFullscreenNode(null);
    setComposerBanner({ kind: 'delivered', agentText: '正在原节点旁生成带标题字幕的包装视频' });
    void submitStudioNode(node.id, newId, {
      title: `${node.data.title} · 字幕包装`,
      prompt: packPrompt,
    }, '生成失败');
  };

  const handleSendFollowUp = async () => {
    const clean = followUpText.trim();
    if (!clean || !activeCanvasId || sendingFollowUp) return;
    const rt = useRuntimeStore.getState();
    const curAgentModel = usePreferencesStore.getState().agentModel;
    if (
      !rt.providerStatus.loaded ||
      !isAgentProviderConfigured(curAgentModel, rt.providerStatus)
    ) {
      rt.showToast(
        isVolcengineAgentModel(curAgentModel)
          ? '请先在设置中配置火山方舟 API Key 后再向智能体发送追问'
          : '请先在设置中配置 DeepSeek API Key 后再向智能体发送追问',
        'warning',
      );
      rt.openSettingsModal(true, 'providers');
      return;
    }
    const originCanvasId = activeCanvasId;
    const targetThreadId = useCanvasStore.getState().activeThreadId || undefined;
    setSendingFollowUp(true);
    setFollowUpText('');
    try {
      const res = await triggerReceptionRun(originCanvasId, clean, {
        selectedNodeIds: [node.id],
        threadId: targetThreadId,
      });
      if (useCanvasStore.getState().activeCanvasId !== originCanvasId) return;
      if (res.status === 'queued') {
        showToast('已发送追问至右侧智能体', 'info');
        setComposerBanner({ kind: 'delivered', agentText: '已排队，将在下一步处理你的插话' });
      } else {
        useRuntimeStore.getState().setActiveRun(res.run_id, res.status, res.thread_id);
        showToast('已发送追问至右侧智能体', 'info');
        setComposerBanner({ kind: 'delivered', agentText: `已向 Agent 发送修改需求：${clean}` });
      }
    } catch (err) {
      if (useCanvasStore.getState().activeCanvasId !== originCanvasId) return;
      setFollowUpText((prev) => (prev.trim() ? prev : clean));
      const msg = err instanceof Error ? err.message : '发送失败';
      showToast(msg, 'warning');
      setComposerBanner({
        kind: 'error',
        text: msg,
      });
    } finally {
      setSendingFollowUp(false);
    }
  };

  const promptsDiffer =
    Boolean(leftVerObj && rightVerObj) &&
    (leftVerObj?.prompt || '').trim() !== (rightVerObj?.prompt || '').trim();

  const isTransparentBg =
    node.data.modality === 'image' && Boolean(node.data.params?.transparent_bg);
  const darkStageSurfaceCls = isTransparentBg
    ? 'bg-[#14161c] [color-scheme:dark] bg-[linear-gradient(45deg,#252832_25%,transparent_25%),linear-gradient(-45deg,#252832_25%,transparent_25%),linear-gradient(45deg,transparent_75%,#252832_75%),linear-gradient(-45deg,transparent_75%,#252832_75%)] bg-[length:20px_20px] bg-[position:0_0,0_10px,10px_-10px,-10px_0]'
    : 'bg-[#0b0c0f] [color-scheme:dark]';

  const hasUpperDockRow = versions.length > 1 || (canEditActiveCanvas && editMode);
  const hasLowerDockRow = Boolean(displayedPrompt) || canEditActiveCanvas;
  const hasBottomDock = hasUpperDockRow || hasLowerDockRow;

  return createPortal(
    <div
      ref={loupeRootRef}
      tabIndex={-1}
      role="dialog"
      aria-modal="true"
      aria-label={`${node.data.title || '媒体节点'} 全屏审片视图`}
      style={{ zIndex: LAYERS.STUDIO }}
      className="fixed inset-0 flex flex-col bg-canvas/96 text-fg backdrop-blur-md"
    >
      {/* Top Bar */}
      <header className="flex min-h-[56px] shrink-0 items-center justify-between gap-3 border-b border-line bg-shell/95 px-6 py-2.5">
        {/* Left: Back + Modality Icon + Title + Version Badge */}
        <div className="flex min-w-0 items-center gap-2.5">
          <Button
            variant="secondary"
            size="sm"
            onClick={() => openFullscreenNode(null)}
            icon={<ArrowLeft className="h-3.5 w-3.5" />}
          >
            <span>返回</span>
            <Kbd>Esc</Kbd>
          </Button>

          {(() => {
            const HeaderModIcon = getModalityIcon(node.data.modality);
            return (
              <HeaderModIcon
                className="h-3.5 w-3.5 shrink-0 text-fg-muted"
                strokeWidth={1.75}
              />
            );
          })()}

          <span className="max-w-[220px] truncate text-[13px] font-semibold text-fg">
            {node.data.title}{duplicateLabel(nodes, node.id, copy)}
          </span>

          {(versions.length > 0 || nodeVersionsCount > 0) && (
            <Badge className="tabular-nums">
              {previewVersion != null && '只读预览 '}v{displayedVersion?.version ?? activeVerNum}
            </Badge>
          )}
        </div>

        {/* Center: View/Diff SegmentedControl + Hold-\ Hint */}
        <div className="flex min-w-0 items-center gap-1.5 overflow-x-auto sm:gap-2">
          {historyIncomplete && (historyFailed ? (
            <Button size="sm" variant="ghost" onClick={() => {
              // The retry button disappears immediately. Keep keyboard navigation in the viewer.
              const root = loupeRootRef.current;
              (root?.querySelector<HTMLElement>('header [role="tab"][aria-selected="true"]') ?? root)?.focus();
              setHistoryAttempt(n => n + 1);
            }}>
              {copy('重新加载版本', '重新載入版本', 'Reload versions')}
            </Button>
          ) : (
            <span role="status" className="shrink-0">
              <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" />
              <span className="sr-only">{copy('正在加载版本', '正在載入版本', 'Loading versions')}</span>
            </span>
          ))}
          {viewModeOptions.length > 1 && (
            <SegmentedControl
              ariaLabel="预览模式"
              size="sm"
              options={viewModeOptions}
              value={activeLoupeViewMode}
              onChange={handleSelectViewMode}
            />
          )}

          {prevVer && !isComparing && (
            <button
              type="button"
              onMouseDown={() => applyComparingPrev(true)}
              onMouseUp={() => applyComparingPrev(false)}
              onMouseLeave={() => applyComparingPrev(false)}
              className={`inline-flex h-7 items-center gap-1.5 rounded-[8px] border px-2.5 text-[12px] font-medium transition-colors cursor-pointer ${
                comparingPrev
                  ? 'border-accent/40 bg-accent-soft text-accent'
                  : 'border-line bg-control text-fg-muted hover:border-line-strong hover:text-fg'
              }`}
            >
              <Eye className="h-3.5 w-3.5" />
              <Kbd>\</Kbd>
              <span>对比上一版</span>
            </button>
          )}
        </div>

        {/* Right: Split Version, Studio Toggle, Download, Close */}
        <div className="flex shrink-0 items-center gap-2">
          {canWriteCanvas && displayedVersion && (
            <Button
              variant="secondary"
              size="sm"
              onClick={handleApplyToCanvas}
              icon={<ExternalLink className="h-3.5 w-3.5" />}
            >
              另存 v{displayedVersion.version} 为新节点
            </Button>
          )}

          {canEditActiveCanvas && (
            <Button
              variant="secondary"
              size="sm"
              onClick={() => setEditMode((v) => !v)}
              icon={<Wand2 className="h-3.5 w-3.5" />}
              className={editMode ? 'border-accent/45 bg-accent-soft text-accent' : ''}
            >
              <span>打开工坊</span>
              <Kbd>E</Kbd>
            </Button>
          )}

          {displayUrl && (
            <button
              type="button"
              disabled={downloading}
              onClick={() => void handleDownloadMedia()}
              className="inline-flex h-7 shrink-0 items-center justify-center gap-1.5 rounded-[8px] border border-line bg-control px-2.5 text-[12px] font-medium whitespace-nowrap text-fg transition-colors hover:border-line-strong hover:bg-hover disabled:opacity-60 cursor-pointer"
            >
              {downloading ? (
                <Loader2 className="h-3.5 w-3.5 animate-spin" />
              ) : (
                <Download className="h-3.5 w-3.5" />
              )}
              <span>{downloading ? '下载中…' : isComparing || comparingPrev || previewVersion != null
                ? `下载 v${displayedVersion?.version ?? activeVerNum}` : '下载'}</span>
            </button>
          )}

          <IconButton
            onClick={() => openFullscreenNode(null)}
            aria-label="关闭全屏审片"
            className="-mr-1"
          >
            <X className="h-4 w-4" />
          </IconButton>
        </div>
      </header>

      {/* Center Stage */}
      <div className="relative flex min-h-0 flex-1 flex-col items-center justify-center overflow-y-auto px-6 py-4 md:px-14">
        {currentIdx >= 0 && loupeMediaNodes.length > 1 && !isComparing && (
          <button
            type="button"
            aria-label="上一个媒体节点"
            onClick={() => {
              const prev =
                loupeMediaNodes[(currentIdx - 1 + loupeMediaNodes.length) % loupeMediaNodes.length];
              openFullscreenNode(prev.id, false);
            }}
            className="absolute left-5 flex h-9 w-9 items-center justify-center rounded-[8px] border border-line-strong bg-elevated/90 text-fg-muted shadow-lm-md transition-colors hover:bg-control hover:text-fg cursor-pointer"
          >
            <ArrowLeft className="h-4 w-4" />
          </button>
        )}

        {isComparing ? (
          <div className="flex w-full max-w-5xl flex-col items-center gap-3.5">
            {/* Compare Version Selector Bar */}
            <div className="flex flex-wrap items-center justify-center gap-2.5 rounded-[12px] border border-line-strong bg-elevated px-3.5 py-2 text-[12px] shadow-lm-md">
              <label className="inline-flex items-center gap-1.5">
                <span className="text-[11px] font-medium text-fg-muted">基准版 (左)</span>
                <select
                  value={leftVerObj?.version ?? leftVerNum}
                  onChange={(e) => setLeftVerNum(Number(e.target.value))}
                  className="h-7 rounded-[8px] border border-line bg-control px-2.5 text-[12px] font-medium text-fg tabular-nums outline-none focus:border-accent cursor-pointer"
                >
                  {versions.map((v) => (
                    <option key={`l_${v.version}`} value={v.version}>
                      v{v.version}
                      {v.version === primaryVersion ? ' (当前主版)' : ''}
                    </option>
                  ))}
                </select>
              </label>

              <IconButton
                size="sm"
                title="左右互换对比版本"
                onClick={() => {
                  const prevL = leftVerObj?.version ?? leftVerNum;
                  const prevR = rightVerObj?.version ?? rightVerNum;
                  setLeftVerNum(prevR);
                  setRightVerNum(prevL);
                }}
              >
                <ArrowLeftRight className="h-3.5 w-3.5" />
              </IconButton>

              <label className="inline-flex items-center gap-1.5">
                <span className="text-[11px] font-medium text-fg-muted">对比版 (右)</span>
                <select
                  value={rightVerObj?.version ?? rightVerNum}
                  onChange={(e) => setRightVerNum(Number(e.target.value))}
                  className="h-7 rounded-[8px] border border-line bg-control px-2.5 text-[12px] font-medium text-fg tabular-nums outline-none focus:border-accent cursor-pointer"
                >
                  {versions.map((v) => (
                    <option key={`r_${v.version}`} value={v.version}>
                      v{v.version}
                      {v.version === primaryVersion ? ' (当前主版)' : ''}
                    </option>
                  ))}
                </select>
              </label>

              {node.data.modality === 'video' && (
                <>
                  <span className="h-4 w-px bg-line-strong" />
                  <div className="flex items-center gap-1.5">
                    <Button
                      variant="primary"
                      size="sm"
                      onClick={handleToggleSyncVideoPlay}
                      icon={
                        syncVideoPlaying ? (
                          <Pause className="h-3 w-3 fill-current" />
                        ) : (
                          <Play className="h-3 w-3 fill-current" />
                        )
                      }
                    >
                      同步播放 / 暂停
                    </Button>
                    <Button
                      variant="secondary"
                      size="sm"
                      onClick={handleRestartSyncVideos}
                      icon={<RotateCcw className="h-3 w-3" />}
                    >
                      重头同播
                    </Button>
                  </div>
                </>
              )}
            </div>

            {/* Image Split-Slider Mode */}
            {node.data.modality === 'image' && imageCompareMode === 'slider' && (
              <div className="flex flex-col items-center gap-2.5">
                <div
                  ref={sliderBoxRef}
                  onPointerDown={handleSliderPointerDown}
                  onPointerMove={handleSliderPointerMove}
                  onPointerUp={handleSliderPointerUp}
                  onPointerCancel={handleSliderPointerUp}
                  className={`relative inline-flex max-w-full items-center justify-center overflow-hidden rounded-[12px] border border-line shadow-lm-lg select-none touch-none cursor-ew-resize ${darkStageSurfaceCls}`}
                >
                  {/* Right (After) Base Layer */}
                  <img
                    src={rightUrl}
                    alt={`v${rightVerObj?.version ?? rightVerNum}`}
                    draggable={false}
                    style={
                      isTransparentBg ? { clipPath: `inset(0 0 0 ${sliderPct}%)` } : undefined
                    }
                    className="pointer-events-none block max-h-[54vh] max-w-full object-contain select-none"
                  />

                  {/* Left (Before) Clipped Overlay Layer */}
                  <img
                    src={leftUrl}
                    alt={`v${leftVerObj?.version ?? leftVerNum}`}
                    draggable={false}
                    style={{ clipPath: `inset(0 ${100 - sliderPct}% 0 0)` }}
                    className="pointer-events-none absolute inset-0 h-full w-full object-contain select-none"
                  />

                  {/* Corner Version Badges */}
                  <span className="pointer-events-none absolute top-3 left-3 rounded-[6px] border border-white/15 bg-[#0b0c0f]/80 px-2 py-1 text-[11px] font-medium text-white tabular-nums backdrop-blur-xs">
                    基准 v{leftVerObj?.version ?? leftVerNum}
                  </span>
                  <span className="pointer-events-none absolute top-3 right-3 rounded-[6px] border border-white/15 bg-[#0b0c0f]/80 px-2 py-1 text-[11px] font-medium text-white tabular-nums backdrop-blur-xs">
                    对比 v{rightVerObj?.version ?? rightVerNum}
                  </span>

                  {/* Draggable Vertical Divider Line + Central Handle */}
                  <div
                    style={{ left: `${sliderPct}%` }}
                    className="pointer-events-none absolute inset-y-0 w-[2px] -translate-x-1/2 bg-accent shadow-lm-sm"
                  >
                    <div className="absolute top-1/2 left-1/2 flex h-7 w-7 -translate-x-1/2 -translate-y-1/2 items-center justify-center rounded-[8px] border border-line-strong bg-elevated text-fg shadow-lm-md">
                      <ArrowLeftRight className="h-3.5 w-3.5" />
                    </div>
                  </div>
                </div>

                {canPromote && (
                  <div className="flex items-center gap-2">
                    {leftVerObj && leftVerObj.version !== primaryVersion && (
                      <Button
                        variant="secondary"
                        size="sm"
                        onClick={() => handleSetMainVersion(leftVerObj.version)}
                        className="tabular-nums"
                      >
                        将左图 v{leftVerObj.version} 设为主版本
                      </Button>
                    )}
                    {rightVerObj && rightVerObj.version !== primaryVersion && (
                      <Button
                        variant="secondary"
                        size="sm"
                        onClick={() => handleSetMainVersion(rightVerObj.version)}
                        className="tabular-nums"
                      >
                        将右图 v{rightVerObj.version} 设为主版本
                      </Button>
                    )}
                  </div>
                )}
              </div>
            )}

            {/* Image Side-by-Side Diff Mode */}
            {node.data.modality === 'image' && imageCompareMode === 'side_by_side' && (
              <div className="grid w-full grid-cols-1 gap-4 md:grid-cols-2">
                {(
                  [
                    { side: '基准版 (左)', ver: leftVerObj, url: leftUrl },
                    { side: '对比版 (右)', ver: rightVerObj, url: rightUrl },
                  ] as const
                ).map((item, idx) => {
                  const vNum = item.ver?.version ?? (idx === 0 ? leftVerNum : rightVerNum);
                  const isMain = vNum === primaryVersion;
                  const promptStr = (item.ver?.prompt || '').trim();
                  return (
                    <div
                      key={`${item.side}_${vNum}`}
                      className="flex flex-col overflow-hidden rounded-[12px] border border-line-strong bg-panel shadow-lm-md"
                    >
                      <div className="flex items-center justify-between gap-2 border-b border-line px-3.5 py-2.5">
                        <div className="flex items-center gap-2">
                          <Badge className="tabular-nums">v{vNum}</Badge>
                          <span className="text-[12px] font-medium text-fg">{item.side}</span>
                          {item.ver?.resolution && (
                            <span className="text-[11px] text-fg-faint tabular-nums">
                              · {item.ver.resolution}
                            </span>
                          )}
                        </div>

                        {isMain ? (
                          <Badge tone="ok">
                            <Check className="h-3 w-3" />
                            <span>当前主版本</span>
                          </Badge>
                        ) : canPromote ? (
                          <Button
                            variant="secondary"
                            size="sm"
                            onClick={() => handleSetMainVersion(vNum)}
                          >
                            设为主版本
                          </Button>
                        ) : null}
                      </div>

                      <div
                        className={`flex h-[40vh] items-center justify-center p-3 ${darkStageSurfaceCls}`}
                      >
                        <img
                          src={item.url}
                          alt={`v${vNum}`}
                          className="max-h-full max-w-full rounded-[8px] object-contain"
                        />
                      </div>

                      <div className="border-t border-line px-3.5 py-2.5">
                        <div className="mb-1 flex items-center justify-between text-[11px] text-fg-faint">
                          <span>版本提示词</span>
                          {promptsDiffer && <Badge tone="warn">提示词有变更</Badge>}
                        </div>
                        <p className="line-clamp-2 text-[12px] leading-relaxed text-fg-muted">
                          {promptStr || '未记录提示词'}
                        </p>
                      </div>
                    </div>
                  );
                })}
              </div>
            )}

            {/* Video Side-by-Side Sync Player */}
            {node.data.modality === 'video' && (
              <div className="grid w-full grid-cols-1 gap-4 md:grid-cols-2">
                {(
                  [
                    {
                      side: '基准版 (左)',
                      ver: leftVerObj,
                      url: leftUrl,
                      vRef: leftVideoRef,
                    },
                    {
                      side: '对比版 (右)',
                      ver: rightVerObj,
                      url: rightUrl,
                      vRef: rightVideoRef,
                    },
                  ] as const
                ).map((item, idx) => {
                  const vNum = item.ver?.version ?? (idx === 0 ? leftVerNum : rightVerNum);
                  const isMain = vNum === primaryVersion;
                  const promptStr = (item.ver?.prompt || '').trim();
                  const realVid = isVideoResource(
                    item.url,
                    item.ver?.mime_type ?? node.data.output?.mime_type,
                  );

                  return (
                    <div
                      key={`vid_${item.side}_${vNum}`}
                      className="flex flex-col overflow-hidden rounded-[12px] border border-line-strong bg-panel shadow-lm-md"
                    >
                      <div className="flex items-center justify-between gap-2 border-b border-line px-3.5 py-2.5">
                        <div className="flex items-center gap-2">
                          <Badge className="tabular-nums">v{vNum}</Badge>
                          <span className="text-[12px] font-medium text-fg">{item.side}</span>
                        </div>

                        {isMain ? (
                          <Badge tone="ok">
                            <Check className="h-3 w-3" />
                            <span>当前主版本</span>
                          </Badge>
                        ) : canPromote ? (
                          <Button
                            variant="secondary"
                            size="sm"
                            onClick={() => handleSetMainVersion(vNum)}
                          >
                            设为主版本
                          </Button>
                        ) : null}
                      </div>

                      <div className="flex h-[40vh] items-center justify-center bg-[#0b0c0f] p-3 [color-scheme:dark]">
                        {realVid ? (
                          <video
                            ref={item.vRef}
                            src={item.url}
                            controls
                            loop
                            playsInline
                            muted={idx === 1}
                            onPlay={() => {
                              useAudioPlaybackStore.getState().stop();
                              setSyncVideoPlaying(true);
                            }}
                            onPause={() => {
                              const lvPaused = leftVideoRef.current?.paused ?? true;
                              const rvPaused = rightVideoRef.current?.paused ?? true;
                              if (lvPaused && rvPaused) setSyncVideoPlaying(false);
                            }}
                            className="max-h-full max-w-full rounded-[8px] object-contain"
                          />
                        ) : (
                          <img
                            src={item.url}
                            alt={`v${vNum}`}
                            className="max-h-full max-w-full rounded-[8px] object-contain"
                          />
                        )}
                      </div>

                      <div className="border-t border-line px-3.5 py-2.5">
                        <div className="mb-1 flex items-center justify-between text-[11px] text-fg-faint">
                          <span>版本提示词</span>
                          {promptsDiffer && <Badge tone="warn">提示词有变更</Badge>}
                        </div>
                        <p className="line-clamp-2 text-[12px] leading-relaxed text-fg-muted">
                          {promptStr || '未记录提示词'}
                        </p>
                      </div>
                    </div>
                  );
                })}
              </div>
            )}
          </div>
        ) : (
          <div className="flex max-h-full w-full max-w-4xl flex-col items-center justify-center">
            {(node.data.modality === 'image' || node.data.modality === 'video') &&
              displayUrl &&
              (isRealVideo ? (
                <div className="flex max-h-full w-full flex-col items-center gap-2.5">
                  <div
                    onClick={handleToggleMainVideoPlay}
                    title={vidPlaying ? '点击暂停 (Space)' : '点击播放 (Space)'}
                    className="relative overflow-hidden rounded-[12px] border border-line bg-[#0b0c0f] shadow-lm-lg [color-scheme:dark] cursor-pointer"
                  >
                    <video
                      ref={mainVideoRef}
                      src={displayUrl}
                      autoPlay
                      loop
                      playsInline
                      onPlay={() => {
                        useAudioPlaybackStore.getState().stop();
                        setVidPlaying(true);
                      }}
                      onPause={() => setVidPlaying(false)}
                      onEnded={() => setVidPlaying(false)}
                      onLoadedMetadata={(e) => {
                        const v = e.currentTarget;
                        v.muted = vidMuted;
                        v.volume = Math.max(0, Math.min(1, vidVolume));
                        try {
                          v.playbackRate = vidRate;
                        } catch {
                          // ignore
                        }
                        if (Number.isFinite(v.duration) && v.duration > 0) {
                          setVidDuration(v.duration);
                        }
                        const snap = pendingSeekRestoreRef.current;
                        if (snap) {
                          pendingSeekRestoreRef.current = null;
                          const maxSeek =
                            Number.isFinite(v.duration) && v.duration > 0
                              ? Math.max(0, v.duration - 0.02)
                              : snap.time;
                          const restoredTime = Math.min(Math.max(0, snap.time), maxSeek);
                          try {
                            v.currentTime = restoredTime;
                          } catch {
                            // ignore unbuffered seek
                          }
                          setVidCurrentTime(restoredTime);
                          if (snap.resumePlay) {
                            useAudioPlaybackStore.getState().stop();
                            void v.play().catch(() => {});
                          } else {
                            v.pause();
                            setVidPlaying(false);
                          }
                          return;
                        }
                        setVidCurrentTime(v.currentTime || 0);
                      }}
                      onDurationChange={(e) => {
                        const d = e.currentTarget.duration;
                        if (Number.isFinite(d) && d > 0) {
                          setVidDuration(d);
                        }
                      }}
                      onTimeUpdate={(e) => {
                        setVidCurrentTime(e.currentTarget.currentTime || 0);
                      }}
                      className="block max-h-[55vh] max-w-full object-contain select-none"
                    />
                  </div>

                  {/* Always-visible Persistent Custom Video Transport Bar (min(560px, 92vw) even for 9:16 portrait videos) */}
                  <div
                    onClick={(e) => e.stopPropagation()}
                    className="flex w-[min(560px,92vw)] flex-wrap items-center gap-2.5 rounded-[12px] border border-line-strong bg-elevated/95 px-3 py-2 text-[12px] text-fg shadow-lm-md backdrop-blur-md select-none"
                  >
                    <button
                      type="button"
                      onClick={handleToggleMainVideoPlay}
                      title={vidPlaying ? '暂停 (Space)' : '播放 (Space)'}
                      aria-label={vidPlaying ? '暂停' : '播放'}
                      className="inline-flex h-7 w-7 shrink-0 items-center justify-center rounded-[8px] bg-accent text-accent-fg shadow-lm-sm transition-opacity hover:opacity-90 cursor-pointer"
                    >
                      {vidPlaying ? (
                        <Pause className="h-3.5 w-3.5 fill-current" />
                      ) : (
                        <Play className="ml-0.5 h-3.5 w-3.5 fill-current" />
                      )}
                    </button>

                    <input
                      type="range"
                      min={0}
                      max={vidDuration > 0 ? vidDuration : 1}
                      step={0.01}
                      value={vidDuration > 0 ? Math.min(vidCurrentTime, vidDuration) : 0}
                      disabled={vidDuration <= 0}
                      aria-label="视频播放进度"
                      onChange={(e) => {
                        const nextTime = Number(e.target.value);
                        setVidCurrentTime(nextTime);
                        if (mainVideoRef.current && Number.isFinite(nextTime)) {
                          try {
                            mainVideoRef.current.currentTime = nextTime;
                          } catch {
                            // ignore unbuffered seek
                          }
                        }
                      }}
                      className="h-1.5 min-w-[110px] flex-1 accent-[var(--lm-accent)] cursor-pointer disabled:opacity-45"
                    />

                    <span className="shrink-0 font-mono text-[11px] font-medium text-fg-muted tabular-nums">
                      {formatMediaTime(vidCurrentTime)} /{' '}
                      {formatMediaTime(
                        vidDuration > 0
                          ? vidDuration
                          : Number(activeMeta?.duration ?? node.data.output?.duration ?? 0),
                      )}
                    </span>

                    <div className="flex shrink-0 items-center gap-1.5">
                      <button
                        type="button"
                        onClick={() => setVidMuted((m) => !m)}
                        title={vidMuted || vidVolume <= 0.001 ? '取消静音' : '静音'}
                        aria-label={vidMuted || vidVolume <= 0.001 ? '取消静音' : '静音'}
                        className="inline-flex h-7 w-7 items-center justify-center rounded-[7px] text-fg-muted transition-colors hover:bg-control hover:text-fg cursor-pointer"
                      >
                        {vidMuted || vidVolume <= 0.001 ? (
                          <VolumeX className="h-3.5 w-3.5" />
                        ) : (
                          <Volume2 className="h-3.5 w-3.5" />
                        )}
                      </button>
                      <input
                        type="range"
                        min={0}
                        max={1}
                        step={0.05}
                        value={vidMuted ? 0 : vidVolume}
                        aria-label="视频音量"
                        onChange={(e) => {
                          const v = Number(e.target.value);
                          setVidVolume(v);
                          if (v > 0 && vidMuted) {
                            setVidMuted(false);
                          }
                        }}
                        className="hidden h-1 w-14 accent-[var(--lm-accent)] sm:block cursor-pointer"
                      />
                    </div>

                    <button
                      type="button"
                      onClick={handleCycleVideoRate}
                      title="切换播放倍速 (0.75x / 1x / 1.25x / 1.5x / 2x)"
                      className={`inline-flex h-7 min-w-[40px] shrink-0 items-center justify-center rounded-[7px] border px-2 text-[11px] font-semibold tabular-nums transition-colors cursor-pointer ${
                        vidRate !== 1
                          ? 'border-accent/40 bg-accent-soft text-accent'
                          : 'border-line bg-control text-fg-muted hover:border-line-strong hover:text-fg'
                      }`}
                    >
                      {vidRate}x
                    </button>

                    {canEditActiveCanvas && (
                      <button
                        type="button"
                        disabled={capturingFrame}
                        onClick={() => void handleCaptureCurrentFrameToCanvas()}
                        title="截取当前画面帧并作为新图片节点添加到画布右侧"
                        className="inline-flex h-7 shrink-0 items-center gap-1 rounded-[7px] border border-line bg-control px-2.5 text-[11px] font-medium text-fg transition-colors hover:border-accent/45 hover:bg-accent-soft hover:text-accent disabled:opacity-50 cursor-pointer"
                      >
                        {capturingFrame ? (
                          <Loader2 className="h-3.5 w-3.5 animate-spin" />
                        ) : (
                          <Camera className="h-3.5 w-3.5" />
                        )}
                        <span>抓拍当前帧</span>
                      </button>
                    )}
                  </div>
                </div>
              ) : node.data.modality === 'image' ? (
                <ImageProof key={node.id + ':' + (displayedVersion?.version ?? activeVerNum) + ':' + displayUrl}
                  nodes={nodes} src={displayUrl} title={node.data.title} surface={darkStageSurfaceCls}
                  revision={displayedVersion ? displayedVersion.image_revision : node.data.output?.image_revision} />
              ) : (
                <div
                  className={`overflow-hidden rounded-[12px] border border-line shadow-lm-lg ${darkStageSurfaceCls}`}
                >
                  <img
                    src={displayUrl}
                    alt={node.data.title}
                    className="block max-h-[62vh] max-w-full object-contain"
                  />
                </div>
              ))}

            {lineage && <p className="my-1 max-w-full truncate text-center text-xs text-fg-muted" title={lineage}>{lineage}</p>}
            {receipt && <p className="my-2 text-center text-xs text-fg-muted tabular-nums">{receipt}</p>}
            {node.data.modality === 'audio' && displayUrl && (
              <div className="flex w-[460px] max-w-full flex-col items-center gap-4 rounded-[16px] border border-line-strong bg-panel p-6 shadow-lm-lg">
                <div className="flex items-center gap-2.5">
                  <span className="flex h-8 w-8 items-center justify-center rounded-[8px] border border-line bg-control text-[var(--lm-mod-audio)]">
                    <AudioLines className="h-4 w-4" />
                  </span>
                  <span className="text-[14px] font-semibold text-fg">{node.data.title}</span>
                </div>
                <audio
                  ref={audioRef}
                  controls
                  autoPlay
                  src={displayUrl}
                  onPlay={() => useAudioPlaybackStore.getState().stop()}
                  className="w-full"
                />
                <div className="flex items-center gap-2">
                  <Button
                    variant="secondary"
                    size="sm"
                    icon={<RotateCcw className="h-3 w-3" />}
                    onClick={() => {
                      if (audioRef.current) {
                        audioRef.current.currentTime = Math.max(
                          0,
                          audioRef.current.currentTime - 10,
                        );
                      }
                    }}
                  >
                    快退 10s
                  </Button>
                  <Button
                    variant="secondary"
                    size="sm"
                    icon={<RotateCw className="h-3 w-3" />}
                    onClick={() => {
                      if (audioRef.current) audioRef.current.currentTime += 10;
                    }}
                  >
                    快进 10s
                  </Button>
                </div>
                {displayedPrompt && (
                  <p className="text-center text-[12px] leading-relaxed text-fg-muted">
                    文稿：{displayedPrompt}
                  </p>
                )}
              </div>
            )}
          </div>
        )}

        {currentIdx >= 0 && loupeMediaNodes.length > 1 && !isComparing && (
          <button
            type="button"
            aria-label="下一个媒体节点"
            onClick={() => {
              const next = loupeMediaNodes[(currentIdx + 1) % loupeMediaNodes.length];
              openFullscreenNode(next.id, false);
            }}
            className="absolute right-5 flex h-9 w-9 items-center justify-center rounded-[8px] border border-line-strong bg-elevated/90 text-fg-muted shadow-lm-md transition-colors hover:bg-control hover:text-fg cursor-pointer"
          >
            <ArrowRight className="h-4 w-4" />
          </button>
        )}
      </div>

      {/* Unified Cohesive Bottom Loupe Dock */}
      {hasBottomDock && (
        <div className="shrink-0 px-5 pt-1 pb-4">
          <div className="mx-auto w-full max-w-3xl rounded-[12px] border border-line-strong bg-elevated/95 p-2.5 shadow-lm-lg backdrop-blur-md">
            {/* Optional Upper Row: Version Selector Chips + Quick Studio Launch */}
            {hasUpperDockRow && (
              <div
                className={`flex flex-wrap items-center justify-between gap-2 ${
                  hasLowerDockRow ? 'mb-2 border-b border-line pb-2' : ''
                }`}
              >
                {versions.length > 1 && (
                  <div className="flex flex-wrap items-center gap-1">
                    {versions.map((v) => (
                      <Chip
                        key={v.version}
                        active={v.version === activeVerNum}
                        onClick={() => {
                          pendingSeekRestoreRef.current = null;
                          setCompareOpen(false);
                          openFullscreenNode(node.id, false, v.version === primaryVersion ? undefined : v.version);
                        }}
                        className="tabular-nums"
                      >
                        {v.version === primaryVersion ? '主版' : '预览'} v{v.version}
                      </Chip>
                    ))}
                    {canPromote && previewVersion != null && previewVersion !== primaryVersion &&
                      versions.some((v) => v.version === previewVersion) && (
                      <Chip onClick={() => void handleSetMainVersion(previewVersion)}>将 v{previewVersion} 设为主版</Chip>
                    )}
                  </div>
                )}

                {canEditActiveCanvas && editMode && (
                  <div className="flex flex-wrap items-center gap-1.5">
                    {node.data.modality === 'image' && (
                      <>
                        <Chip
                          onClick={() => {
                            openFullscreenNode(null);
                            openImageStudio(node.id, 'crop');
                          }}
                        >
                          <Crop className="h-3.5 w-3.5" />
                          <span>裁剪</span>
                        </Chip>
                        <Chip
                          onClick={() => {
                            openFullscreenNode(null);
                            openImageStudio(node.id, 'inpaint');
                          }}
                        >
                          <Wand2 className="h-3.5 w-3.5" />
                          <span>局部重绘</span>
                        </Chip>
                        <Chip
                          onClick={() => {
                            openFullscreenNode(null);
                            openImageStudio(node.id, 'relight');
                          }}
                        >
                          <Sun className="h-3.5 w-3.5" />
                          <span>打光</span>
                        </Chip>
                        <Chip
                          onClick={() => {
                            openFullscreenNode(null);
                            openImageStudio(node.id, 'cutout');
                          }}
                        >
                          <Layers className="h-3.5 w-3.5" />
                          <span>抠图</span>
                        </Chip>
                        <Chip
                          onClick={() => {
                            openFullscreenNode(null);
                            openImageStudio(node.id, 'split');
                          }}
                        >
                          <Grid className="h-3.5 w-3.5" />
                          <span>宫格切分</span>
                        </Chip>
                        <Chip
                          onClick={() => {
                            openFullscreenNode(null);
                            openImageStudio(node.id, 'angle');
                          }}
                        >
                          <Camera className="h-3.5 w-3.5" />
                          <span>多角度</span>
                        </Chip>
                      </>
                    )}

                    {node.data.modality === 'video' && (
                      <>
                        {hasTimelineSpec && (
                          <Chip
                            active
                            onClick={() => {
                              openFullscreenNode(null);
                              openStoryboardPlayer({ timelineNodeId: node.id });
                            }}
                            className="hover:bg-accent hover:text-accent-fg"
                          >
                            <Clapperboard className="h-3.5 w-3.5" />
                            <span>时间轴精修</span>
                          </Chip>
                        )}
                        <Chip
                          onClick={() => {
                            openFullscreenNode(null);
                            openVideoStudio(node.id, 'trim');
                          }}
                        >
                          <Scissors className="h-3.5 w-3.5" />
                          <span>视频修剪</span>
                        </Chip>
                        <Chip
                          onClick={() => {
                            openFullscreenNode(null);
                            openVideoStudio(node.id, 'trim');
                          }}
                        >
                          <Captions className="h-3.5 w-3.5" />
                          <span>字幕烧录</span>
                        </Chip>
                        <Chip
                          onClick={() => {
                            openFullscreenNode(null);
                            openVideoStudio(node.id, 'retake');
                          }}
                        >
                          <Sparkles className="h-3.5 w-3.5" />
                          <span>重拍延长</span>
                        </Chip>
                        <Chip onClick={handleVideoPackage}>
                          <Wand2 className="h-3.5 w-3.5" />
                          <span>字幕包装</span>
                        </Chip>
                      </>
                    )}

                    {node.data.modality === 'audio' && (
                      <>
                        <Chip
                          onClick={() => {
                            openFullscreenNode(null);
                            openAudioStudio(node.id, 'trim');
                          }}
                        >
                          <Scissors className="h-3.5 w-3.5" />
                          <span>音频精修</span>
                        </Chip>
                        <Chip
                          onClick={() => {
                            openFullscreenNode(null);
                            openAudioStudio(node.id, 'subtitles');
                          }}
                        >
                          <Captions className="h-3.5 w-3.5" />
                          <span>提取字幕</span>
                        </Chip>
                      </>
                    )}
                  </div>
                )}
              </div>
            )}

            {/* Lower Row: Copy Prompt + Agent Follow-up Input + Warm-Amber Send Button */}
            {hasLowerDockRow && (
              <div className="flex items-center gap-2">
                {displayedPrompt && (
                  <button
                    type="button"
                    onClick={async () => {
                      try {
                        if (!navigator.clipboard?.writeText) {
                          throw new Error('Clipboard unavailable');
                        }
                        await navigator.clipboard.writeText(displayedPrompt);
                        setCopied(true);
                        window.setTimeout(() => setCopied(false), 1400);
                      } catch {
                        showToast('复制失败，请检查浏览器剪贴板权限', 'warning');
                      }
                    }}
                    title="点击复制提示词"
                    className={`h-8 shrink-0 items-center gap-1.5 truncate rounded-[8px] border border-line bg-control px-2.5 text-[12px] text-fg-muted transition-colors hover:border-line-strong hover:text-fg cursor-pointer ${
                      canEditActiveCanvas ? 'hidden max-w-[220px] sm:inline-flex' : 'inline-flex max-w-full flex-1'
                    }`}
                  >
                    {copied ? (
                      <Check className="h-3.5 w-3.5 shrink-0 text-ok" />
                    ) : (
                      <Copy className="h-3.5 w-3.5 shrink-0" />
                    )}
                    <span className="truncate">{copied ? '已复制提示词' : displayedPrompt}</span>
                  </button>
                )}

                {canEditActiveCanvas && (
                  <>
                    <Input
                      type="text"
                      value={followUpText}
                      onChange={(e) => setFollowUpText(e.target.value)}
                      onKeyDown={(e) => {
                        if (e.nativeEvent.isComposing || e.keyCode === 229) return;
                        if (e.key === 'Enter') {
                          e.preventDefault();
                          void handleSendFollowUp();
                        }
                      }}
                      placeholder="输入修改意见，交由 Agent 继续迭代当前节点..."
                      className="flex-1"
                    />
                    <button
                      type="button"
                      disabled={!followUpText.trim() || sendingFollowUp}
                      title="发送 (Enter)"
                      aria-label="发送"
                      onClick={() => void handleSendFollowUp()}
                      className="lm-press inline-flex h-8 w-8 shrink-0 items-center justify-center rounded-full bg-cta text-cta-fg shadow-lm-cta transition-all hover:bg-cta-hover disabled:pointer-events-none disabled:opacity-45 cursor-pointer"
                    >
                      {sendingFollowUp ? (
                        <Loader2 className="h-4 w-4 animate-spin" />
                      ) : (
                        <ArrowUp className="h-4 w-4" strokeWidth={2} aria-hidden="true" />
                      )}
                    </button>
                  </>
                )}
              </div>
            )}
          </div>
        </div>
      )}
    </div>,
    document.body,
  );
}
