import { videoSound } from '@/config/models/videoAudio';
import { SubtitleProof } from './SubtitleProof';
import { TimeInput } from './TimeInput';
import { useCopy } from '@/lib/localeText';
import { nodeLabel } from '@/lib/nodeIdentity';
import { expectedSource } from '@/lib/mediaIdentity';
import { StudioFrame } from './StudioFrame';
import { useModalFocus } from '@/hooks/useDialogFocus';
import { mediaSeconds, pixelSize } from '@/lib/mediaFacts';
import { StudioSourceNotice, useStudioSource } from './studioSource';
import { clipDuration, clipRange, clipSeconds, updateTail } from './clipRange';
import { capturedFrameLabels } from '@/lib/mediaLabels';
import { captureMediaTarget } from '../nodes/shared/mediaTarget';
import { syncClipResults } from '../nodes/shared/mediaResults';
import { connectDerivedProvenanceEdge, submitStudioNode, type StudioOperation, markStudioResultDone, useStudioOperation } from './studioActions';
import { useEffect, useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import {
  AlertCircle,
  AudioLines,
  Camera,
  Captions,
  ChevronDown,
  ChevronUp,
  Clapperboard,
  Eraser,
  Film,
  ImagePlus,
  Loader2,
  Pause,
  Play,
  RotateCcw,
  Scissors,
  Sparkles,
  Wand2,
} from 'lucide-react';
import {
  Badge,
  Button,
  Checkbox,
  Chip,
  HelpTip,
  Input,
  SegmentedControl,
  type SegmentedOption,
  Slider,
  Switch,
  Textarea,
} from '@/components/ui';
import {
  clampVideoDurationForModel,
  clampVideoRatioForModel,
  clampVideoResolutionForModel,
  getVideoModelCapabilities,
  isKling45VideoModel,
  isKlingVideoModel,
  isNodeModelProviderConfigured,
  isWan22S2vModel,
  isWan30VideoModel,
  resolveCanonicalNodeModel,
  VIDEO_MODELS,
} from '@/config/models';
import { useEscapeLayer } from '@/hooks/useEscapeLayer';
import { usePresence } from '@/hooks/usePresence';
import {
  analyzeVideoBreakdownApi,
  applyVideoBreakdownApi,
  clipVideoNodeApi,
  type NodeVideoClipResponse,
  uploadAssetFile,
  type VideoBreakdownAnalyzeResponse,
  type VideoBreakdownShotItem,
} from '@/lib/api';
import { resolveActiveCanvasUploadSpace } from '@/lib/canvasUpload';
import { LAYERS } from '@/lib/layers';
import { captureVideoFrameToFile } from '@/lib/mediaTools';
import { placeImageCopy } from './imageCopy';
import { useAudioPlaybackStore } from '@/store/useAudioPlaybackStore';
import {
  runWithoutTemporalHistory,
  useCanvasStore,
} from '@/store/useCanvasStore';
import { useRuntimeStore, type VideoStudioTool } from '@/store/useRuntimeStore';
import type { LumenMediaNode, LumenNode } from '@/types/canvas';

const EMPTY_NODES: LumenNode[] = [];
const SEEDANCE_25_FLAGSHIP_MODEL_ID = 'volcengine:doubao-seedance-2-5-260628';
const WAN_30_VIDEO_MODEL_ID = 'dashscope:wan3.0-video';
const VIDEO_REPLACE_ERASE_PROVIDER_HINT =
  '局部替换/擦除需配置火山方舟（Seedance）或阿里云百炼（万相 Wan 3.0）';
const VIDEO_RETAKE_PREPEND_PROVIDER_HINT =
  '镜头重拍与片头延长需配置火山方舟（Seedance）或阿里云百炼（万相 Wan 3.0）';

const VIDEO_TOOL_OPTIONS: SegmentedOption<VideoStudioTool>[] = [
  { value: 'breakdown', label: '分镜拉片', icon: <Clapperboard className="h-3.5 w-3.5" /> },
  { value: 'trim', label: '剪辑与截帧', icon: <Scissors className="h-3.5 w-3.5" /> },
  { value: 'retake', label: '镜头重拍 / 延长', icon: <Camera className="h-3.5 w-3.5" /> },
  { value: 'replace', label: '视频替换', icon: <Wand2 className="h-3.5 w-3.5" /> },
  { value: 'erase', label: '视频移除', icon: <Eraser className="h-3.5 w-3.5" /> },
];

function formatTimecode(sec: number): string {
  const s = Math.max(0, Number(sec) || 0);
  const mins = Math.floor(s / 60);
  const rem = s - mins * 60;
  return `${String(mins).padStart(2, '0')}:${rem.toFixed(1).padStart(4, '0')}`;
}

const CAPTURED_FRAME_RATIOS: ReadonlyArray<readonly [string, number]> = [
  ['16:9', 16 / 9],
  ['9:16', 9 / 16],
  ['1:1', 1],
  ['4:3', 4 / 3],
  ['3:4', 3 / 4],
  ['21:9', 21 / 9],
] as const;

function inferCapturedFrameCanonicalRatio(width?: number | null, height?: number | null): string | null {
  const w = Number(width);
  const h = Number(height);
  if (!Number.isFinite(w) || !Number.isFinite(h) || w <= 0 || h <= 0) return null;
  const ar = w / h;
  let best = '16:9';
  let bestDist = Number.POSITIVE_INFINITY;
  for (const [label, targetAr] of CAPTURED_FRAME_RATIOS) {
    const dist = Math.abs(Math.log(ar / targetAr));
    if (dist < bestDist) {
      bestDist = dist;
      best = label;
    }
  }
  return best;
}

async function decodeImageFileDims(file: File): Promise<{ w: number; h: number } | null> {
  if (typeof createImageBitmap === 'function') {
    try {
      const bmp = await createImageBitmap(file);
      const w = Math.round(bmp.width);
      const h = Math.round(bmp.height);
      bmp.close?.();
      if (w > 0 && h > 0) return { w, h };
    } catch {
      // fall back to HTMLImageElement below
    }
  }
  if (typeof Image === 'undefined' || typeof URL === 'undefined' || !URL.createObjectURL) {
    return null;
  }
  const objUrl = URL.createObjectURL(file);
  try {
    return await new Promise<{ w: number; h: number } | null>((resolve) => {
      const img = new Image();
      img.onload = () => {
        const w = Math.round(img.naturalWidth || img.width || 0);
        const h = Math.round(img.naturalHeight || img.height || 0);
        resolve(w > 0 && h > 0 ? { w, h } : null);
      };
      img.onerror = () => resolve(null);
      img.src = objUrl;
    });
  } finally {
    URL.revokeObjectURL(objUrl);
  }
}

type VideoStudioBusyAction =
  | 'capture:first'
  | 'capture:current'
  | 'capture:last'
  | 'trim'
  | 'extract_audio'
  | 'split'
  | 'burn_subtitles'
  | 'extend_last_frame'
  | 'breakdown_analyze'
  | 'breakdown_apply'
  | null;

function isSubtitleLikeNode(n: LumenMediaNode): boolean {
  const title = (n.data.title || '').trim();
  const body = (n.data.output?.text || n.data.prompt || '').trim();
  return title.includes('字幕') || body.includes('-->') || body.includes('字幕');
}

function captionText(n?: LumenMediaNode) {
  return (n?.data.output?.text || n?.data.prompt || '').trim();
}

export function VideoStudioModal() {
  const copy = useCopy();
  const beginOperation = useStudioOperation('videoStudioNodeId');
  const nodeId = useRuntimeStore((s) => s.videoStudioNodeId);
  const activeTool = useRuntimeStore((s) => s.videoStudioTool);
  const openVideoStudio = useRuntimeStore((s) => s.openVideoStudio);
  const setNodeRuntime = useRuntimeStore((s) => s.setNodeRuntime);
  const setComposerBanner = useRuntimeStore((s) => s.setComposerBanner);
  const showToast = useRuntimeStore((s) => s.showToast);
  const pulseFlashingNodes = useRuntimeStore((s) => s.pulseFlashingNodes);
  const pulseHighlightNode = useRuntimeStore((s) => s.pulseHighlightNode);
  const requestViewportFocus = useRuntimeStore((s) => s.requestViewportFocus);
  const providerStatus = useRuntimeStore((s) => s.providerStatus);
  const openSettingsModal = useRuntimeStore((s) => s.openSettingsModal);
  const hasAnyConfiguredI2vVideoProvider =
    !providerStatus.loaded ||
    VIDEO_MODELS.some(
      (m) =>
        !isWan22S2vModel(m.id) &&
        getVideoModelCapabilities(m.id).maxImages >= 1 &&
        isNodeModelProviderConfigured('video', m.id, providerStatus),
    );

  const canEditActiveCanvas = useCanvasStore((s) => s.canEditActiveCanvas);
  const nodes = useCanvasStore((s) => (nodeId ? s.nodes : EMPTY_NODES));
  const addNode = useCanvasStore((s) => s.addNode);
  const onConnect = useCanvasStore((s) => s.onConnect);
  const branchDownstreamNode = useCanvasStore((s) => s.branchDownstreamNode);
  const upsertServerNodesAndEdges = useCanvasStore((s) => s.upsertServerNodesAndEdges);

  const videoRef = useRef<HTMLVideoElement | null>(null);
  const backdropPointerDownRef = useRef(false);
  const [measured, setMeasured] = useState(false);
  const previewStopAtRef = useRef<number | null>(null);
  const bdReqSeqRef = useRef<number>(0);

  const [busyAction, setBusyAction] = useState<VideoStudioBusyAction>(null);
  const [busyMessage, setBusyMessage] = useState('');
  const busy = busyAction !== null;

  // Trim / Split / Subtitle Burn state
  const [videoDuration, setVideoDuration] = useState(15);
  const [inSec, setInSec] = useState(0);
  const [outSec, setOutSec] = useState(5);
  const [previewingSegment, setPreviewingSegment] = useState(false);
  const [splitCount, setSplitCount] = useState<2 | 3 | 4>(3);
  const [subtitle, setSubtitle] = useState<{ id: string; text: string }>();
  const selectedSubtitleNodeId = subtitle?.id ?? '';
  const [subtitlePosition, setSubtitlePosition] = useState<'top' | 'bottom'>('bottom');

  // Retake / Extend state
  const [cameraMove, setCameraMove] = useState('平滑推进');
  const [shotScale, setShotScale] = useState('中景');
  const [extendPrompt, setExtendPrompt] = useState('');

  // Replace / Erase state
  const [targetDesc, setTargetDesc] = useState('');
  const [replaceDesc, setReplaceDesc] = useState('');
  const [refImageNodeId, setRefImageNodeId] = useState<string>('');

  // Shot Breakdown & Replication Workbench state
  const [bdSensitivity, setBdSensitivity] = useState<'auto' | 'fine' | 'coarse'>('auto');
  const [bdMaxShots, setBdMaxShots] = useState<number>(8);
  const [bdAdaptationHint, setBdAdaptationHint] = useState<string>('');
  const [bdResult, setBdResult] = useState<VideoBreakdownAnalyzeResponse | null>(null);
  const [bdShots, setBdShots] = useState<VideoBreakdownShotItem[]>([]);
  const [bdSelectedIndices, setBdSelectedIndices] = useState<number[]>([]);
  const [bdExpandedIndex, setBdExpandedIndex] = useState<number | null>(null);
  const [bdActiveShotIndex, setBdActiveShotIndex] = useState<number | null>(null);
  const [bdIncludeSummaryCard, setBdIncludeSummaryCard] = useState<boolean>(true);
  const [bdIncludeReplication, setBdIncludeReplication] = useState<boolean>(true);
  const [bdConnectOrigFrame, setBdConnectOrigFrame] = useState<boolean>(false);
  const [bdExtractClips, setBdExtractClips] = useState<boolean>(false);

  const node = nodes.find(
    (n): n is LumenMediaNode =>
      n.id === nodeId && n.type === 'mediaNode' && n.data.modality === 'video',
  );
  const videoUrl = node?.data.output?.url || node?.data.output?.thumbnail_url || '';
  const open = Boolean(node && videoUrl);
  const isOpen = open;
  const presence = usePresence(open, 200);
  const modal = useModalFocus(open);
  const source = useStudioSource(open ? node : undefined);

  const lastNodeRef = useRef<LumenMediaNode | null>(null);
  const lastUrlRef = useRef('');
  if (node && videoUrl) {
    lastNodeRef.current = node;
    lastUrlRef.current = videoUrl;
  }

  useEscapeLayer(
    isOpen,
    () => {
      if (!busy) openVideoStudio(null);
      return true;
    },
    LAYERS.STUDIO,
  );

  // Register soft-lock editing presence while open
  useEffect(() => {
    if (!isOpen || !nodeId || !canEditActiveCanvas) return;
    useRuntimeStore.getState().setLocalEditingNodeId(nodeId);
    return () => {
      if (useRuntimeStore.getState().localEditingNodeId === nodeId) {
        useRuntimeStore.getState().setLocalEditingNodeId(null);
      }
    };
  }, [isOpen, nodeId, canEditActiveCanvas]);

  useEffect(() => {
    if (!open || !nodeId) {
      backdropPointerDownRef.current = false;
      previewStopAtRef.current = null;
      setPreviewingSegment(false);
      return;
    }
    backdropPointerDownRef.current = false;
    setMeasured(false);
    previewStopAtRef.current = null;
    bdReqSeqRef.current += 1;
    const curNode = useCanvasStore
      .getState()
      .nodes.find(
        (n): n is LumenMediaNode =>
          n.id === nodeId && n.type === 'mediaNode' && n.data.modality === 'video',
      );
    const rawDeclaredDur = Number(
      curNode?.data.output?.duration ?? curNode?.data.params?.duration ?? 5,
    );
    const fallbackDur = clipDuration(rawDeclaredDur, 5);
    setBusyAction(null);
    setBusyMessage('');
    setVideoDuration(fallbackDur);
    setInSec(0);
    setOutSec(fallbackDur);
    setPreviewingSegment(false);
    setSplitCount(3);
    setSubtitle(undefined);
    setSubtitlePosition('bottom');
    setCameraMove('平滑推进');
    setShotScale('中景');
    if (!source.changed) setExtendPrompt('');
    if (!source.changed) setTargetDesc('');
    if (!source.changed) setReplaceDesc('');
    setRefImageNodeId('');
    setBdSensitivity('auto');
    setBdMaxShots(8);
    if (!source.changed) setBdAdaptationHint('');
    setBdResult(null);
    setBdShots([]);
    setBdSelectedIndices([]);
    setBdExpandedIndex(null);
    setBdActiveShotIndex(null);
    setBdIncludeSummaryCard(true);
    setBdIncludeReplication(true);
    setBdConnectOrigFrame(false);
    setBdExtractClips(false);
  }, [open, nodeId, source.key]);

  useEffect(() => {
    if (previewStopAtRef.current === null) return;
    previewStopAtRef.current = null;
    videoRef.current?.pause();
    setPreviewingSegment(false);
    setBdActiveShotIndex(null);
  }, [inSec, outSec, activeTool]);

  const subtitleTextNodes = useMemo(() => {
    const list = nodes.filter(
      (n): n is LumenMediaNode =>
        n.type === 'mediaNode' &&
        !n.hidden &&
        n.data.modality === 'text' &&
        Boolean((n.data.output?.text || n.data.prompt || '').trim()),
    );
    return [...list].sort((a, b) => {
      const aSub = isSubtitleLikeNode(a) ? 0 : 1;
      const bSub = isSubtitleLikeNode(b) ? 0 : 1;
      return aSub - bSub;
    });
  }, [nodes]);

  const imageNodes = useMemo(
    () =>
      nodes.filter(
        (n): n is LumenMediaNode =>
          n.id !== nodeId &&
          n.type === 'mediaNode' &&
          !n.hidden &&
          n.data.modality === 'image' &&
          Boolean(n.data.output?.url),
      ),
    [nodes, nodeId],
  );

  const selectedRefImageNode = useMemo(
    () => imageNodes.find((im) => im.id === refImageNodeId) ?? null,
    [imageNodes, refImageNodeId],
  );

  const activeNode = node ?? lastNodeRef.current;
  const activeVideoUrl = videoUrl || lastUrlRef.current;

  if (!presence.mounted || !activeNode || !activeVideoUrl || typeof document === 'undefined') {
    return null;
  }

  const isRealVideo =
    Boolean(activeNode.data.output?.mime_type?.startsWith('video/')) ||
    /^blob:/i.test(activeVideoUrl) ||
    /\.(mp4|mov|webm|m4v)(\?|$)/i.test(activeVideoUrl);

  const staleSubtitle = !!subtitle && captionText(subtitleTextNodes.find(n => n.id === subtitle.id)) !== subtitle.text;
  const subtitleOptions = {
    subtitle_node_id: subtitle?.id,
    expected_subtitle_text: subtitle?.text,
    subtitle_position: subtitlePosition,
  };
  const trimOptions = {
    mode: 'trim' as const,
    expected_source: expectedSource(activeNode.data.output),
    ...clipRange(inSec, outSec, videoDuration),
    ...subtitleOptions,
  };
  const hasTrim = trimOptions.start_sec > 0 || trimOptions.end_sec != null;
  const canClip = canEditActiveCanvas && !activeNode.data.locked && isRealVideo;
  const validRange = Math.round(outSec * 1000) - Math.round(inSec * 1000) >= 200;

  const guardWritable = (): boolean => {
    if (!useCanvasStore.getState().canEditActiveCanvas) {
      showToast('当前画布为只读浏览模式，无法修改或生成节点', 'warning');
      return false;
    }
    return true;
  };

  const handlePreviewSegment = () => {
    const vid = videoRef.current;
    if (!vid || !isRealVideo) return;
    if (previewingSegment) {
      previewStopAtRef.current = null;
      vid.pause();
      setPreviewingSegment(false);
      return;
    }
    const safeStart = Math.max(0, Math.min(inSec, Math.max(0, videoDuration - 0.1)));
    const safeEnd = Math.max(safeStart + 0.2, Math.min(outSec, videoDuration));
    previewStopAtRef.current = safeEnd;
    setPreviewingSegment(true);
    try {
      vid.currentTime = safeStart;
    } catch {
      // ignore unbuffered seek error
    }
    void vid.play().catch(() => {
      previewStopAtRef.current = null;
      setPreviewingSegment(false);
    });
  };

  const finalizeVideoClipSuccess = async (
    op: StudioOperation,
    res: NodeVideoClipResponse,
    customSuccessText?: string,
  ) => {
    const fromItems = (res.items ?? [])
      .map((it) => it.node_id)
      .filter((id): id is string => Boolean(id));
    const createdNodeIds =
      fromItems.length > 0 ? fromItems : res.node_id ? [res.node_id] : [];

    if (!createdNodeIds.length) throw new Error('未确认视频处理结果，请刷新画布核对');
    if (!await syncClipResults(op, createdNodeIds)) return;
    for (const nid of createdNodeIds) markStudioResultDone(nid);

    openVideoStudio(null);

    if (createdNodeIds.length > 0) {
      const idSet = new Set(createdNodeIds);
      runWithoutTemporalHistory(() => {
        useCanvasStore.setState((s) => ({
          nodes: s.nodes.map((n) => ({ ...n, selected: idSet.has(n.id) })),
        }));
      });
      pulseFlashingNodes(createdNodeIds);
      pulseHighlightNode(createdNodeIds[0]);
      requestViewportFocus({ nodeIds: createdNodeIds, highlight: true, ts: Date.now() });
    }

    const successText = customSuccessText || '已写入视频副本';
    showToast(successText, 'success');
  };

  // Capture current, first, or last frame into a connected canvas image node
  const handleCaptureFrame = async (mode: 'current' | 'first' | 'last') => {
    if (!guardWritable() || busy) return;
    const originCanvasId = useCanvasStore.getState().activeCanvasId;
    setBusyAction(`capture:${mode}`);
    setBusyMessage('正在提取高清视频帧...');
    const op = beginOperation(activeNode.id);
    try {
      const { title, label, filename } = capturedFrameLabels(
        activeNode.data.title, mode, videoRef.current?.currentTime,
      );
      const file = await captureVideoFrameToFile(
        activeVideoUrl,
        mode,
        filename,
        videoRef.current,
        { canvasId: originCanvasId, nodeId: activeNode.id },
      );
      if (!op.writable()) return;
      const [uploaded, decodedDims] = await Promise.all([
        uploadAssetFile(file, { ...resolveActiveCanvasUploadSpace(), operation: '视频抓帧', signal: op.signal }),
        decodeImageFileDims(file),
      ]);
      if (!op.writable()) return;

      const vidW = Math.round(videoRef.current?.videoWidth || 0);
      const vidH = Math.round(videoRef.current?.videoHeight || 0);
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
      const frameW = upW || decodedDims?.w || vidW || Number(activeNode.data.output?.width) || 0;
      const frameH = upH || decodedDims?.h || vidH || Number(activeNode.data.output?.height) || 0;
      const ratio =
        inferCapturedFrameCanonicalRatio(frameW, frameH) ||
        (CAPTURED_FRAME_RATIOS.some(([r]) => r === specRatio) ? specRatio : null);

      const curNodes = useCanvasStore.getState().nodes;
      const srcW = activeNode.measured?.width ?? activeNode.data.cardWidth ?? 336;
      const placement = placeImageCopy(curNodes, activeNode,
        { x: activeNode.position.x + srcW + 64, y: activeNode.position.y },
        file, uploaded, frameW, frameH, ratio, title, `来自视频「${activeNode.data.title}」的${label}`, label);
      const nid = addNode('image', placement.position, placement.patch);
      if (nid) {
        await connectDerivedProvenanceEdge(activeNode.id, nid);
        if (!op.current()) return;
        if (!markStudioResultDone(nid)) return;
        pulseFlashingNodes([nid]);
        pulseHighlightNode(nid);
      }
      openVideoStudio(null);
      showToast('已抓拍当前帧到画布', 'success');
    } catch (err) {
      if (!op.current()) return;
      const msg = err instanceof Error ? err.message : '截取视频帧失败';
      showToast(msg, 'warning');
      setComposerBanner({
        kind: 'error',
        text: msg,
      });
    } finally {
      if (op.ownsPanel()) {
        setBusyAction(null);
        setBusyMessage('');
      }
    }
  };

  const runStudioDirect = (
    targetNodeId: string,
    titleText: string,
    promptText: string,
    paramsObj?: Record<string, unknown>,
    modelOverride?: string,
  ) => {
    if (!targetNodeId) return;
    const execModel = modelOverride ?? activeNode.data.model;
    void submitStudioNode(activeNode.id, targetNodeId, {
      title: titleText,
      prompt: promptText,
      ...(modelOverride ? { model: modelOverride } : {}),
      ...(paramsObj ? { params: paramsObj } : {}),
    }, '生成失败', execModel);
  };

  const editSourceModel = !activeNode.data.params?.is_uploaded && activeNode.data.model &&
    getVideoModelCapabilities(activeNode.data.model).supportsEditExtend
    ? resolveCanonicalNodeModel('video', activeNode.data.model) : null;
  const editSetupModel = editSourceModel || SEEDANCE_25_FLAGSHIP_MODEL_ID;
  const hasNativeVideoEditProvider = !providerStatus.loaded || (editSourceModel
    ? isNodeModelProviderConfigured('video', editSourceModel, providerStatus)
    : providerStatus.arkEnabled || isNodeModelProviderConfigured('video', WAN_30_VIDEO_MODEL_ID, providerStatus));
  const handleExportTrimmed = async (removeAudio = false) => {
    if (!guardWritable() || busy || !canClip || !validRange || staleSubtitle) return;
    setBusyAction('trim');
    setBusyMessage(
      selectedSubtitleNodeId
        ? '正在修剪并烧录字幕…'
        : '正在修剪并转码…',
    );
    const op = beginOperation(activeNode.id);
    try {
      const res = await clipVideoNodeApi(activeNode.id, {
        ...trimOptions,
        remove_audio: removeAudio,
        save_to_canvas: true,
      }, op.signal);
      await finalizeVideoClipSuccess(op, res);
    } catch (err) {
      if (!op.current()) return;
      const msg = err instanceof Error ? err.message : '导出修剪副本失败';
      showToast(msg, 'warning');
    } finally {
      if (op.ownsPanel()) {
        setBusyAction(null);
        setBusyMessage('');
      }
    }
  };

  const handleExtractAudioTrack = async () => {
    if (!guardWritable() || busy) return;
    setBusyAction('extract_audio');
    setBusyMessage('正在提取选段纯音轨 (WAV)...');
    const op = beginOperation(activeNode.id);
    try {
      const res = await clipVideoNodeApi(activeNode.id, {
        expected_source: expectedSource(activeNode.data.output),
        mode: 'extract_audio',
        ...clipRange(inSec, outSec, videoDuration),
        output_format: 'wav',
        save_to_canvas: true,
      }, op.signal);
      await finalizeVideoClipSuccess(
        op,
        res,
        '已写入 WAV 音轨',
      );
    } catch (err) {
      if (!op.current()) return;
      const msg = err instanceof Error ? err.message : '提取选段音轨失败';
      showToast(msg, 'warning');
    } finally {
      if (op.ownsPanel()) {
        setBusyAction(null);
        setBusyMessage('');
      }
    }
  };

  const handleSmartSceneSplit = async () => {
    if (!guardWritable() || busy) return;
    setBusyAction('split');
    setBusyMessage(`正在切分为 ${splitCount} 段…`);
    const op = beginOperation(activeNode.id);
    try {
      const res = await clipVideoNodeApi(activeNode.id, {
        expected_source: expectedSource(activeNode.data.output),
        mode: 'split',
        split_count: splitCount,
        save_to_canvas: true,
      }, op.signal);
      await finalizeVideoClipSuccess(op, res);
    } catch (err) {
      if (!op.current()) return;
      const msg = err instanceof Error ? err.message : '视频分段切分失败';
      showToast(msg, 'warning');
    } finally {
      if (op.ownsPanel()) {
        setBusyAction(null);
        setBusyMessage('');
      }
    }
  };

  const handleBurnSubtitlesOnly = async () => {
    if (!guardWritable() || busy || !canClip || staleSubtitle || !selectedSubtitleNodeId) return;
    setBusyAction('burn_subtitles');
    setBusyMessage('正在烧录全片字幕…');
    const op = beginOperation(activeNode.id);
    try {
      const res = await clipVideoNodeApi(activeNode.id, {
        expected_source: expectedSource(activeNode.data.output),
        mode: 'burn_subtitles',
        ...subtitleOptions,
        save_to_canvas: true,
      }, op.signal);
      await finalizeVideoClipSuccess(op, res);
    } catch (err) {
      if (!op.current()) return;
      const msg = err instanceof Error ? err.message : '烧录字幕成片失败';
      showToast(msg, 'warning');
      setComposerBanner({ kind: 'error', text: msg });
    } finally {
      if (op.ownsPanel()) {
        setBusyAction(null);
        setBusyMessage('');
      }
    }
  };

  const resolveEditExtendTargetModel = (): string | null => {
    const curStatus = useRuntimeStore.getState().providerStatus;
    const rawNodeModel =
      typeof activeNode.data.model === 'string' ? activeNode.data.model.trim() : '';
    const isUploadedSource = Boolean(activeNode.data.params?.is_uploaded);
    if (rawNodeModel && !isUploadedSource && editSourceModel) {
      return curStatus.loaded && isNodeModelProviderConfigured('video', editSourceModel, curStatus)
        ? editSourceModel : null;
    }
    if (!curStatus.loaded || curStatus.arkEnabled) {
      return SEEDANCE_25_FLAGSHIP_MODEL_ID;
    }
    if (isNodeModelProviderConfigured('video', WAN_30_VIDEO_MODEL_ID, curStatus)) {
      return WAN_30_VIDEO_MODEL_ID;
    }
    return null;
  };

  const resolveForwardExtendFallbackModel = (): string | null => {
    const curStatus = useRuntimeStore.getState().providerStatus;
    const rawNodeModel =
      typeof activeNode.data.model === 'string' ? activeNode.data.model.trim() : '';
    const isUploadedSource = Boolean(activeNode.data.params?.is_uploaded);
    if (rawNodeModel && !isUploadedSource) {
      const canonical = resolveCanonicalNodeModel('video', rawNodeModel);
      const curCaps = getVideoModelCapabilities(canonical);
      if (
        !isWan22S2vModel(canonical) &&
        curCaps.maxImages >= 1 &&
        (!curStatus.loaded || isNodeModelProviderConfigured('video', canonical, curStatus))
      ) {
        return canonical;
      }
    }
    const firstConfigured = VIDEO_MODELS.find(
      (m) =>
        !isWan22S2vModel(m.id) &&
        getVideoModelCapabilities(m.id).maxImages >= 1 &&
        (!curStatus.loaded || isNodeModelProviderConfigured('video', m.id, curStatus)),
    );
    return firstConfigured?.id ?? null;
  };

  const buildInheritedVideoRefParams = (
    overrides: Record<string, unknown>,
    targetModel?: string,
  ): Record<string, unknown> => {
    const next: Record<string, unknown> = { ...(activeNode.data.params ?? {}) };
    delete next.first_frame_url;
    delete next.last_frame_url;
    delete next.first_frame;
    delete next.last_frame;
    delete next.is_uploaded;
    delete next.source;
    delete next.is_draft;
    delete next.draft;
    delete next.draft_task_id;
    delete next.reference_videos;
    delete next.reference_images;
    delete next.reference_audios;
    delete next.web_search;
    if ('generate_audio' in overrides) {
      delete next.with_audio;
      if (typeof next.audio === 'boolean' && activeNode.data.model?.includes('seedance')) delete next.audio;
      if (isKlingVideoModel(activeNode.data.model)) delete next.sound;
    }
    const merged: Record<string, unknown> = {
      ...next,
      ...overrides,
    };
    const effModel = targetModel ?? activeNode.data.model;
    const effRes = clampVideoResolutionForModel(
      merged.resolution,
      effModel,
      '720p',
    );
    if (merged.resolution !== undefined) {
      merged.resolution = effRes;
    }
    if (merged.duration !== undefined) {
      merged.duration = clampVideoDurationForModel(merged.duration, effModel, effRes);
    }
    if (merged.ratio !== undefined) {
      merged.ratio = clampVideoRatioForModel(merged.ratio, effModel);
    }
    if (effModel && isKlingVideoModel(effModel) && !isKling45VideoModel(effModel)) {
      merged.kling_mode = effRes === '1080p' ? 'pro' : 'std';
    } else {
      delete merged.kling_mode;
    }
    return merged;
  };

  const handleForwardExtendViaLastFrame = async (continuationModel: string) => {
    const originCanvasId = useCanvasStore.getState().activeCanvasId;
    setBusyAction('extend_last_frame');
    setBusyMessage('正在提取原视频尾帧作为续拍首帧...');
    const op = beginOperation(activeNode.id);
    try {
      const isStaticImageFrameUrl = (cand?: string | null): boolean => {
        if (!cand) return false;
        const trimmed = cand.trim();
        if (!trimmed || trimmed === activeVideoUrl) return false;
        const low = trimmed.toLowerCase();
        if (low.startsWith('data:video/')) return false;
        const cleanPath = low.split('?')[0].split('#')[0];
        if (
          cleanPath.endsWith('.mp4') ||
          cleanPath.endsWith('.mov') ||
          cleanPath.endsWith('.webm') ||
          cleanPath.endsWith('.mkv') ||
          cleanPath.endsWith('.avi') ||
          cleanPath.endsWith('.m4v')
        ) {
          return false;
        }
        return true;
      };
      const safeThumbFallback = isStaticImageFrameUrl(activeNode.data.output?.thumbnail_url)
        ? (activeNode.data.output?.thumbnail_url ?? '').trim()
        : '';
      let resolvedFrameUrl = activeNode.data.output?.last_frame_url || '';
      if (!resolvedFrameUrl && isRealVideo && activeVideoUrl) {
        try {
          const frameFile = await captureVideoFrameToFile(
            activeVideoUrl,
            'last',
            capturedFrameLabels(activeNode.data.title, 'last').filename,
            videoRef.current,
            { canvasId: originCanvasId, nodeId: activeNode.id },
          );
          if (!op.writable()) return;
          const uploaded = await uploadAssetFile(frameFile, { ...resolveActiveCanvasUploadSpace(), operation: '视频抓帧', signal: op.signal });
          if (!op.writable()) return;
          resolvedFrameUrl = uploaded.url;
        } catch {
          if (!op.writable()) return;
          resolvedFrameUrl = safeThumbFallback || (!isRealVideo ? activeVideoUrl : '');
        }
      }
      if (!resolvedFrameUrl) {
        resolvedFrameUrl = safeThumbFallback || (!isRealVideo ? activeVideoUrl : '');
      }
      if (!resolvedFrameUrl) {
        showToast('未能提取当前视频尾帧画面', 'warning');
        return;
      }

      if (!activeNode.data.output?.last_frame_url && resolvedFrameUrl !== activeVideoUrl) {
        const latest = useCanvasStore.getState().nodes.find((n) => n.id === activeNode.id);
        if (latest?.type !== 'mediaNode' || latest.data.output?.url !== activeNode.data.output?.url) return;
        if (latest.data.output?.last_frame_url) {
          resolvedFrameUrl = latest.data.output.last_frame_url;
        } else {
          const saved = await captureMediaTarget(activeNode.id).save({
            output: { ...latest.data.output, last_frame_url: resolvedFrameUrl },
          });
          if (!saved || !op.writable()) return;
        }
      }

      const contCaps = getVideoModelCapabilities(continuationModel);
      const contRes = clampVideoResolutionForModel(
        activeNode.data.params?.resolution,
        continuationModel,
        '720p',
      );
      const contDur = clampVideoDurationForModel(
        activeNode.data.params?.duration ?? 5,
        continuationModel,
        contRes,
      );
      const fallbackRatio = String(
        activeNode.data.output?.ratio || activeNode.data.params?.ratio || '16:9',
      ).trim();
      const contRatio = clampVideoRatioForModel(fallbackRatio || '16:9', continuationModel);
      const continuationParams = buildInheritedVideoRefParams(
        {
          video_mode: 'first_last',
          first_frame_url: resolvedFrameUrl,
          last_frame_url: null,
          ratio: contRatio,
          resolution: contRes,
          duration: contDur,
          generate_audio: contCaps.supportsAudioGenerate
            ? videoSound(activeNode.data.model, activeNode.data.params).enabled
            : false,
        },
        continuationModel,
      );
      delete continuationParams.omni_reference_task_type;

      const newId = branchDownstreamNode(
        activeNode.id,
        'video',
        { slot: 'first_frame' },
        {
          model: continuationModel,
          params: continuationParams,
        },
      );
      if (!newId) return;

      const contPrompt =
        extendPrompt.trim() ||
        '承接首帧画面自然延续主体动作、神态与镜头运动，保持人物外观与光影环境连续一致';
      const fallbackNotice = '当前模型不支持原生视频流延长，已自动提取尾帧作为首帧接续生成';
      setNodeRuntime(newId, { status: 'generating', progress: 0, message: '尾帧接续生成中...' });
      openVideoStudio(null);
      showToast(fallbackNotice, 'info');
      setComposerBanner({ kind: 'delivered', agentText: fallbackNotice });
      runStudioDirect(
        newId,
        `${activeNode.data.title} · 片尾后置延长`,
        contPrompt,
        continuationParams,
        continuationModel,
      );
    } catch (err) {
      if (!op.current()) return;
      const msg = err instanceof Error ? err.message : '提取尾帧接续延长失败';
      showToast(msg, 'warning');
      setComposerBanner({ kind: 'error', text: msg });
    } finally {
      if (op.ownsPanel()) {
        setBusyAction(null);
        setBusyMessage('');
      }
    }
  };

  // Prepend shot (placed to the left, still wired activeNode -> newNode as video_ref!) vs append shot (placed to the right)
  const handleExtendShot = (direction: 'prepend' | 'append') => {
    if (!guardWritable() || busy) return;
    const curStatus = useRuntimeStore.getState().providerStatus;
    const rawNodeModel =
      typeof activeNode.data.model === 'string' ? activeNode.data.model.trim() : '';
    const isUploadedSource = Boolean(activeNode.data.params?.is_uploaded);
    const currentCanonical =
      rawNodeModel && !isUploadedSource
        ? resolveCanonicalNodeModel('video', rawNodeModel)
        : null;
    const currentCaps = currentCanonical ? getVideoModelCapabilities(currentCanonical) : null;

    if (editSourceModel && (!curStatus.loaded || !isNodeModelProviderConfigured('video', editSourceModel, curStatus))) {
      openSettingsModal(true, 'providers', undefined, editSourceModel);
      return;
    }
    const dashKeyReady = isNodeModelProviderConfigured('video', WAN_30_VIDEO_MODEL_ID, curStatus);
    const currentModelConfigured = Boolean(
      currentCanonical &&
        (!curStatus.loaded || isNodeModelProviderConfigured('video', currentCanonical, curStatus)),
    );
    if (
      direction === 'append' &&
      (Boolean(
        currentCanonical && currentCaps && !currentCaps.supportsEditExtend && currentModelConfigured,
      ) ||
        (curStatus.loaded && !curStatus.arkEnabled && !dashKeyReady))
    ) {
      const fallbackModel = resolveForwardExtendFallbackModel();
      if (!fallbackModel) {
        const hintModel = currentCanonical || SEEDANCE_25_FLAGSHIP_MODEL_ID;
        openSettingsModal(true, 'providers', undefined, hintModel);
        return;
      }
      void handleForwardExtendViaLastFrame(fallbackModel);
      return;
    }

    const targetModel = resolveEditExtendTargetModel();
    if (!targetModel) {
      openSettingsModal(true, 'providers', undefined, editSetupModel);
      return;
    }
    const isWan30 = isWan30VideoModel(targetModel);
    const label = direction === 'prepend' ? '片头前置延长' : '片尾后置延长';
    const desc = extendPrompt.trim() || '自然衔接主体动作与镜头运动';
    const prompt =
      direction === 'prepend'
        ? isWan30
          ? `向前延长视频1。在原视频开始之前，${desc}。延长片段的最后一个画面自然衔接视频1首帧，后续角色、道具与特效不得提前出现。`
          : `向前延长@视频1。在原视频开始之前，${desc}。延长片段的最后一个画面自然衔接@视频1首帧，后续角色、道具与特效不得提前出现。`
        : isWan30
          ? `顺着视频1片尾自然延展。延长片段的第一个画面直接承接视频1尾帧，${desc}，保持同一主体连续一致。`
          : `向后延长@视频1。延长片段的第一个画面直接承接@视频1尾帧，${desc}，保持同一主体连续一致。`;
    const fallbackRatio = String(
      activeNode.data.output?.ratio || activeNode.data.params?.ratio || '16:9',
    ).trim();
    const extendParams = buildInheritedVideoRefParams(
      {
        video_mode: 'extend',
        omni_reference_task_type: 'extend',
        ratio: isWan30 ? fallbackRatio || '16:9' : 'adaptive',
        duration: 5,
      },
      targetModel,
    );
    let newId = '';
    if (direction === 'prepend') {
      const nodeW = activeNode.measured?.width ?? activeNode.data.cardWidth ?? 336;
      const curNodes = useCanvasStore.getState().nodes;
      let leftX = activeNode.position.x - nodeW - 64;
      let leftY = activeNode.position.y;
      for (let attempt = 0; attempt < 8; attempt += 1) {
        const collides = curNodes.some(
          (n) =>
            !n.hidden &&
            Math.abs(n.position.x - leftX) < 48 &&
            Math.abs(n.position.y - leftY) < 48,
        );
        if (!collides) break;
        leftY += 240;
      }
      newId = addNode(
        'video',
        { x: leftX, y: leftY },
        {
          model: targetModel,
          params: extendParams,
        },
      );
      if (newId) {
        runWithoutTemporalHistory(() => {
          onConnect(
            {
              source: activeNode.id,
              target: newId,
              sourceHandle: null,
              targetHandle: null,
            },
            { slot: 'video_ref' },
          );
        });
      }
    } else {
      newId = branchDownstreamNode(
        activeNode.id,
        'video',
        { slot: 'video_ref' },
        {
          model: targetModel,
          params: extendParams,
        },
      );
    }
    if (!newId) return;
    setNodeRuntime(newId, { status: 'generating', progress: 0, message: `${label}生成中...` });
    openVideoStudio(null);
    setComposerBanner({
      kind: 'delivered',
      agentText:
        direction === 'prepend'
          ? '已在原节点左侧创建相连的「片头延长」视频节点'
          : '已在原节点右侧创建相连的「片尾延长」视频节点',
    });
    runStudioDirect(newId, `${activeNode.data.title} · ${label}`, prompt, extendParams, targetModel);
  };

  const handleCameraRetake = () => {
    if (!guardWritable() || busy) return;
    const targetModel = resolveEditExtendTargetModel();
    if (!targetModel) {
      openSettingsModal(true, 'providers', undefined, editSetupModel);
      return;
    }
    const isWan30 = isWan30VideoModel(targetModel);
    const prompt = isWan30
      ? `对视频1进行修改：将视频1的运镜调整为${cameraMove}、景别调整为${shotScale}；除机位运镜外其余人物、场景、动作与事件顺序保持视频1原样。`
      : `编辑视频：修改@视频1的运镜为${cameraMove}、景别为${shotScale}；@视频1是唯一编辑母版，除机位运镜外其余人物、场景、动作与事件顺序保持原样。`;
    const fallbackRatio = String(
      activeNode.data.output?.ratio || activeNode.data.params?.ratio || '16:9',
    ).trim();
    const retakeParams = buildInheritedVideoRefParams(
      {
        video_mode: 'edit',
        omni_reference_task_type: 'edit',
        ratio: isWan30 ? fallbackRatio || '16:9' : 'adaptive',
        duration: isWan30 ? Math.max(2, Math.round(videoDuration || 5)) : -1,
      },
      targetModel,
    );
    const newId = branchDownstreamNode(
      activeNode.id,
      'video',
      { slot: 'video_ref' },
      {
        model: targetModel,
        params: retakeParams,
      },
    );
    if (!newId) return;
    setNodeRuntime(newId, { status: 'generating', progress: 0, message: '新机位重拍中...' });
    openVideoStudio(null);
    setComposerBanner({
      kind: 'delivered',
      agentText: `正在右侧生成「${cameraMove} · ${shotScale}」重拍视频`,
    });
    runStudioDirect(newId, `${activeNode.data.title} · ${cameraMove}`, prompt, retakeParams, targetModel);
  };

  const handleReplaceOrErase = () => {
    if (!guardWritable() || busy) return;
    const isErase = activeTool === 'erase';
    const refNode = isErase ? null : selectedRefImageNode;
    const targetModel = resolveEditExtendTargetModel();
    if (!targetModel) {
      openSettingsModal(true, 'providers', undefined, editSetupModel);
      return;
    }
    const isWan30 = isWan30VideoModel(targetModel);
    const label = isErase ? '视频物体删除' : '视频主体替换';
    const cleanTarget = targetDesc.trim();
    const cleanReplace = replaceDesc.trim();
    if (!cleanTarget) {
      showToast(
        isErase ? '请先填写需要删除的目标对象描述' : '请先填写原视频中被替换的对象描述',
        'warning',
      );
      return;
    }
    if (!isErase && !refNode && !cleanReplace) {
      showToast('请选择画布参考图片，或填写替换为的新主体描述', 'warning');
      return;
    }
    const prompt = isErase
      ? isWan30
        ? `对视频1进行修改：删除视频1中的${cleanTarget}并自然补全背景，其余主体、构图、镜头与声音保持视频1原样。`
        : `编辑视频：删除@视频1中的${cleanTarget}并自然补全背景，其余主体、构图、镜头与声音保持@视频1原样。`
      : refNode
        ? isWan30
          ? `对视频1进行修改：把视频1中的${cleanTarget}替换为图1中的主体（仅采用外观与材质，不采用图片背景），继承原对象出现、运动与遮挡时序，其余保持视频1原样。`
          : `编辑视频：把@视频1中的${cleanTarget}替换为@图片1中的主体（仅采用外观与材质，不采用图片背景），继承原对象出现、运动与遮挡时序，其余保持@视频1原样。`
        : isWan30
          ? `对视频1进行修改：把视频1中的${cleanTarget}替换为${cleanReplace}，继承原对象运动与遮挡时序，其余保持视频1原样。`
          : `编辑视频：把@视频1中的${cleanTarget}替换为${cleanReplace}，继承原对象运动与遮挡时序，其余保持@视频1原样。`;
    const fallbackRatio = String(
      activeNode.data.output?.ratio || activeNode.data.params?.ratio || '16:9',
    ).trim();
    const editParams = buildInheritedVideoRefParams(
      {
        video_mode: 'edit',
        omni_reference_task_type: 'edit',
        ratio: isWan30 ? fallbackRatio || '16:9' : 'adaptive',
        duration: isWan30 ? Math.max(2, Math.round(videoDuration || 5)) : -1,
      },
      targetModel,
    );
    const newId = branchDownstreamNode(
      activeNode.id,
      'video',
      { slot: 'video_ref' },
      {
        model: targetModel,
        params: editParams,
      },
    );
    if (!newId) return;
    if (refNode) {
      onConnect(
        { source: refNode.id, target: newId, sourceHandle: null, targetHandle: null },
        { slot: 'reference' },
      );
    }
    setNodeRuntime(newId, { status: 'generating', progress: 0, message: `${label}处理中...` });
    openVideoStudio(null);
    setComposerBanner({ kind: 'delivered', agentText: `正在右侧新节点执行「${label}」` });
    runStudioDirect(newId, `${activeNode.data.title} · ${label}`, prompt, editParams, targetModel);
  };

  const handleSeekAndPlayShot = (shot: VideoBreakdownShotItem) => {
    setBdActiveShotIndex(shot.index);
    const vid = videoRef.current;
    if (!vid || !isRealVideo) return;
    const safeStart = Math.max(0, shot.start_sec);
    const safeEnd = Math.max(safeStart + 0.25, shot.end_sec);
    previewStopAtRef.current = safeEnd;
    setPreviewingSegment(true);
    try {
      vid.currentTime = safeStart;
    } catch {
      // ignore unbuffered seek error
    }
    void vid.play().catch(() => {
      previewStopAtRef.current = null;
      setPreviewingSegment(false);
    });
  };

  const handleAnalyzeVideoBreakdown = async () => {
    if (!guardWritable() || busy) return;
    if (!isRealVideo) {
      showToast('请先上传或生成真实视频文件（MP4/MOV/WEBM）后再执行分镜拉片', 'warning');
      return;
    }
    const reqSeq = ++bdReqSeqRef.current;
    const reqNodeId = activeNode.id;
    const reqCanvasId = useCanvasStore.getState().activeCanvasId;
    setBusyAction('breakdown_analyze');
    setBusyMessage('AI 导演语义切镜与 FFmpeg 毫秒级磁吸抽帧中...');
    const op = beginOperation(activeNode.id);
    try {
      const res = await analyzeVideoBreakdownApi(reqNodeId, {
        max_shots: bdMaxShots,
        sensitivity: bdSensitivity,
        adaptation_hint: bdAdaptationHint.trim() || null,
      }, op.signal);
      if (
        !op.current() || bdReqSeqRef.current !== reqSeq ||
        useCanvasStore.getState().activeCanvasId !== reqCanvasId ||
        useRuntimeStore.getState().videoStudioNodeId !== reqNodeId
      ) {
        return;
      }
      setBdResult(res);
      setBdShots(res.shots);
      setBdSelectedIndices(res.shots.map((s) => s.index));
      setBdExpandedIndex(res.shots[0]?.index ?? null);
      setBdActiveShotIndex(res.shots[0]?.index ?? null);
      showToast(`已拆解出 ${res.shots.length} 个分镜并提取高清首帧`, 'success');
    } catch (err) {
      if (!op.current()) return;
      if (bdReqSeqRef.current !== reqSeq) return;
      const msg = err instanceof Error ? err.message : '视频分镜拉片拆解失败';
      showToast(msg, 'warning');
      setComposerBanner({ kind: 'error', text: msg });
    } finally {
      if (op.ownsPanel() && bdReqSeqRef.current === reqSeq) {
        setBusyAction(null);
        setBusyMessage('');
      }
    }
  };

  const handleUpdateBdShot = (
    shotIndex: number,
    patch: Partial<Pick<VideoBreakdownShotItem, 'title' | 'image_prompt' | 'video_prompt'>>,
  ) => {
    setBdShots((prev) =>
      prev.map((s) => (s.index === shotIndex ? { ...s, ...patch } : s)),
    );
  };

  const handleToggleSelectBdShot = (shotIndex: number) => {
    setBdSelectedIndices((prev) =>
      prev.includes(shotIndex)
        ? prev.filter((idx) => idx !== shotIndex)
        : [...prev, shotIndex].sort((a, b) => a - b),
    );
  };

  const chosenBdShots = bdShots.filter((s) => bdSelectedIndices.includes(s.index));

  const handleApplyVideoBreakdown = async () => {
    if (!guardWritable() || busy || !bdResult) return;
    if (chosenBdShots.length === 0) {
      showToast('请至少勾选 1 个要铺入画布的分镜', 'warning');
      return;
    }
    const reqSeq = ++bdReqSeqRef.current;
    const reqNodeId = activeNode.id;
    const reqCanvasId = useCanvasStore.getState().activeCanvasId;
    setBusyAction('breakdown_apply');
    setBusyMessage(
      bdExtractClips
        ? `正在切分 ${chosenBdShots.length} 段原片并铺入分镜拉片工作流...`
        : `正在将 ${chosenBdShots.length} 组首帧、拉片脚本与复刻骨架铺入画布...`,
    );
    const op = beginOperation(activeNode.id);
    try {
      const res = await applyVideoBreakdownApi(reqNodeId, {
        include_summary_card: bdIncludeSummaryCard,
        include_replication_skeleton: bdIncludeReplication,
        connect_original_frame_to_replica: bdIncludeReplication && bdConnectOrigFrame,
        extract_shot_clips: bdExtractClips,
        aspect_ratio: bdResult.aspect_ratio || specRatio || '16:9',
        summary: bdResult.summary,
        shots: chosenBdShots.map((s, idx) => ({
          index: idx + 1,
          title: s.title.trim() || `镜头 ${idx + 1}`,
          start_sec: s.start_sec,
          end_sec: s.end_sec,
          first_frame_url: s.first_frame_url,
          thumbnail_url: s.thumbnail_url,
          first_frame_object_key: s.first_frame_object_key,
          thumbnail_object_key: s.thumbnail_object_key ?? null,
          first_frame_asset_id: s.first_frame_asset_id ?? null,
          shot_scale: s.shot_scale,
          camera_angle: s.camera_angle,
          camera_movement: s.camera_movement,
          action_desc: s.action_desc,
          audio_dialogue: s.audio_dialogue,
          image_prompt: s.image_prompt,
          video_prompt: s.video_prompt,
        })),
      }, op.signal);
      if (!op.current() || bdReqSeqRef.current !== reqSeq || useCanvasStore.getState().activeCanvasId !== reqCanvasId) {
        return;
      }

      upsertServerNodesAndEdges(res.nodes ?? [], res.edges ?? []);

      const createdIds = res.created_node_ids ?? [];
      if (useRuntimeStore.getState().videoStudioNodeId === reqNodeId) {
        openVideoStudio(null);
      }

      if (createdIds.length > 0) {
        const idSet = new Set(createdIds);
        runWithoutTemporalHistory(() => {
          useCanvasStore.setState((s) => ({
            nodes: s.nodes.map((n) => ({ ...n, selected: idSet.has(n.id) })),
          }));
        });
        pulseFlashingNodes(createdIds);
        pulseHighlightNode(res.group_id || createdIds[0]);
        requestViewportFocus({ nodeIds: createdIds, highlight: true, ts: Date.now() });
      }

      const msg = bdIncludeReplication
        ? `已铺入 ${chosenBdShots.length} 镜拉片首帧、脚本与待生成复刻骨架`
        : `已铺入 ${chosenBdShots.length} 镜拉片首帧与拆解脚本`;
      showToast(msg, 'success');
    } catch (err) {
      if (!op.current()) return;
      if (bdReqSeqRef.current !== reqSeq) return;
      const msg = err instanceof Error ? err.message : '铺入分镜拉片失败';
      showToast(msg, 'warning');
      setComposerBanner({ kind: 'error', text: msg });
    } finally {
      if (op.ownsPanel() && bdReqSeqRef.current === reqSeq) {
        setBusyAction(null);
        setBusyMessage('');
      }
    }
  };

  const syncVideoDurationElement = (el: HTMLVideoElement) => {
    const rawDur = el.duration;
    if (Number.isFinite(rawDur) && rawDur > 0) {
      setMeasured(true);
      const accurateDur = rawDur;
      setVideoDuration(accurateDur);
      // The editor can be used before the first metadata event. Only an
      // untrimmed tail follows a more accurate duration.
      setInSec(prev => Math.max(0, Math.min(prev, accurateDur - 0.2)));
      setOutSec(prev => updateTail(prev, videoDuration, accurateDur));
    }
  };

  const knownDuration = measured || Number(activeNode.data.output?.duration) > 0;
  const selectedSegmentDur = Math.max(0, Math.round(outSec * 1000) - Math.round(inSec * 1000)) / 1000;
  const trimSliderMax = videoDuration;
  const trimMinGap = 0.2;
  const specRatio = String(
    activeNode.data.output?.ratio || activeNode.data.params?.ratio || '',
  ).trim();

  return createPortal(
    <div
      {...modal}
      aria-label="视频剪辑与制作工坊"
      style={{ zIndex: LAYERS.STUDIO }}
      onPointerDown={(e) => {
        backdropPointerDownRef.current = e.target === e.currentTarget;
      }}
      onPointerUp={(e) => {
        if (e.target !== e.currentTarget) {
          backdropPointerDownRef.current = false;
        }
      }}
      onClick={(e) => {
        const shouldClose =
          e.target === e.currentTarget && backdropPointerDownRef.current && !busy;
        backdropPointerDownRef.current = false;
        if (shouldClose) openVideoStudio(null);
      }}
      className={`fixed inset-0 flex items-center justify-center p-4 sm:p-6 transition-opacity duration-180 ease-[cubic-bezier(0.2,0.8,0.2,1)] ${
        presence.active
          ? 'bg-scrim opacity-100'
          : 'pointer-events-none opacity-0'
      }`}
    >
      {source.pending && <StudioSourceNotice onContinue={source.accept} onClose={() => openVideoStudio(null)} />}
      <div
        inert={source.pending}
        onClick={(e) => e.stopPropagation()}
        className={`flex max-h-[calc(100dvh-32px)] sm:max-h-[calc(100dvh-48px)] w-full flex-col overflow-hidden rounded-[24px] border border-line bg-panel text-fg shadow-lm-lg transition-[opacity,transform,max-width] duration-200 ease-[cubic-bezier(0.2,0.8,0.2,1)] ${
          activeTool === 'breakdown' ? 'max-w-[1100px]' : 'max-w-[940px]'
        } ${presence.active ? 'scale-100 opacity-100' : 'scale-[0.98] opacity-0'}`}
      >
        <StudioFrame suspended={source.pending || !open} retryFile={source.failed ? source.retry : undefined} node={activeNode} label="视频工具" closeLabel="关闭视频工坊"
          spec={[specRatio, pixelSize(activeNode.data.output?.width, activeNode.data.output?.height), (knownDuration ? mediaSeconds(videoDuration) : '时长待核')].filter(Boolean).join(' · ')}
          tools={VIDEO_TOOL_OPTIONS}
          value={activeTool} onChange={v => openVideoStudio(activeNode.id, v)} busy={busy}
          onClose={() => openVideoStudio(null)} closeDisabled={busy}
          className={`lm-studio-layout grid min-h-0 flex-1 grid-cols-1 overflow-y-auto md:overflow-hidden ${
            activeTool === 'breakdown'
              ? 'md:grid-cols-[minmax(0,1fr)_448px]'
              : 'md:grid-cols-[minmax(0,1fr)_344px]'
          }`}
        >
          {/* Media Preview Well — dark studio backdrop preserved; NEVER unmount <video ref={videoRef}> when busy */}
          <div className="lm-studio-video flex min-h-0 min-w-0 flex-col items-center justify-center overflow-hidden rounded-[12px] border border-line bg-[#0b0c0f] p-5 [color-scheme:dark]">
            {isRealVideo ? (
              <video
                key={JSON.stringify([activeNode.id, source.key, source.attempt])}
                onError={source.onError} onLoadedData={source.onLoad}
                ref={videoRef}
                src={activeVideoUrl}
                controls
                onPlay={() => useAudioPlaybackStore.getState().stop()}
                onLoadedMetadata={(e) => syncVideoDurationElement(e.currentTarget)}
                onDurationChange={(e) => syncVideoDurationElement(e.currentTarget)}
                onTimeUpdate={(e) => {
                  const stopAt = previewStopAtRef.current;
                  if (stopAt !== null && e.currentTarget.currentTime >= stopAt) {
                    e.currentTarget.pause();
                    try {
                      e.currentTarget.currentTime =
                        activeTool === 'breakdown'
                          ? (bdShots.find((s) => s.index === bdActiveShotIndex)?.start_sec ?? 0)
                          : inSec;
                    } catch {
                      // ignore seek error
                    }
                    previewStopAtRef.current = null;
                    setPreviewingSegment(false);
                  }
                }}
                onEnded={() => {
                  previewStopAtRef.current = null;
                  setPreviewingSegment(false);
                }}
                onPause={() => {
                  if (previewStopAtRef.current !== null && videoRef.current?.paused) {
                    previewStopAtRef.current = null;
                    setPreviewingSegment(false);
                  }
                }}
                className="max-h-[42dvh] max-w-full rounded-[8px] object-contain"
              />
            ) : (
              <img
                src={activeVideoUrl}
                alt={activeNode.data.title}
                className="max-h-[42dvh] max-w-full rounded-[8px] object-contain"
              />
            )}

            {/* Interactive Shot Scrubber Strip when in Breakdown mode */}
            {activeTool === 'breakdown' && bdShots.length > 0 && (
              <div className="mt-3 w-full space-y-1.5">
                <div className="flex items-center justify-end text-[11px] text-white/60">
                  <span className="tabular-nums text-white/75">共 {bdShots.length} 镜</span>
                </div>
                <div className="flex h-7 w-full gap-1 overflow-hidden rounded-[8px] border border-white/12 bg-white/[0.04] p-1">
                  {bdShots.map((shot) => {
                    const isAct = bdActiveShotIndex === shot.index;
                    const isSel = bdSelectedIndices.includes(shot.index);
                    const weight = Math.max(0.4, shot.duration_sec);
                    return (
                      <button
                        key={shot.index}
                        type="button"
                        disabled={busy}
                        style={{ flexGrow: weight, flexBasis: 0 }}
                        title={`镜${String(shot.index).padStart(2, '0')} · ${shot.title} (${formatTimecode(shot.start_sec)} - ${formatTimecode(shot.end_sec)})`}
                        onClick={() => handleSeekAndPlayShot(shot)}
                        className={`flex min-w-[28px] items-center justify-center truncate rounded-[5px] px-1 text-[10px] font-medium tabular-nums transition-colors cursor-pointer ${
                          isAct
                            ? 'bg-accent text-accent-fg shadow-2xs'
                            : isSel
                              ? 'bg-white/16 text-white/90 hover:bg-white/25'
                              : 'bg-white/[0.05] text-white/40 hover:bg-white/12'
                        }`}
                      >
                        镜{String(shot.index).padStart(2, '0')}
                      </button>
                    );
                  })}
                </div>
              </div>
            )}

            {/* Quick Frame Capture Bar */}
            <div className="mt-3 flex flex-wrap items-center justify-center gap-2 text-white">
              {(
                [
                  { id: 'first', label: '截取首帧' },
                  { id: 'current', label: '截取当前帧' },
                  { id: 'last', label: '截取尾帧' },
                ] as const
              ).map((fc) => {
                const isCapturingThis = busyAction === `capture:${fc.id}`;
                return (
                  <button
                    key={fc.id}
                    type="button"
                    disabled={busy || !canClip}
                    onClick={() => void handleCaptureFrame(fc.id)}
                    className="inline-flex h-7 items-center gap-1.5 rounded-[8px] border border-white/14 bg-white/[0.06] px-2.5 text-[12px] font-medium text-white/90 transition-colors hover:bg-white/[0.12] disabled:pointer-events-none disabled:opacity-45 cursor-pointer"
                  >
                    {isCapturingThis ? (
                      <Loader2 className="h-3 w-3 animate-spin" />
                    ) : (
                      <ImagePlus className="h-3 w-3 text-white/75" />
                    )}
                    <span>{fc.label}</span>
                  </button>
                );
              })}
            </div>
          </div>

          {/* Right Inspector Panel */}
          <div className="flex min-h-0 flex-col justify-between rounded-[12px] border border-line bg-panel px-5 pt-5 pb-0 md:overflow-y-auto">
            {activeTool === 'breakdown' && !bdResult && (
              <div className="space-y-3.5">
                <div className="text-[14px] font-semibold text-fg">
                  AI 导演分镜拉片与一键复刻
                </div>

                <div className="space-y-2.5 rounded-[12px] border border-line bg-elevated p-3">
                  <div className="space-y-1.5">
                    <span className="block text-[12px] font-medium text-fg">切镜灵敏度</span>
                    <SegmentedControl
                      kind="radio" ariaLabel="镜头灵敏度"
                      size="sm"
                      fullWidth
                      value={bdSensitivity}
                      onChange={(v) => {
                        if (!busy) setBdSensitivity(v);
                      }}
                      options={[
                        { value: 'auto', label: '智能均衡' },
                        { value: 'fine', label: '精细多镜' },
                        { value: 'coarse', label: '精简长镜' },
                      ]}
                    />
                  </div>

                  <div className="space-y-1 pt-1">
                    <div className="flex items-center justify-between text-[12px]">
                      <span className="font-medium text-fg">最大拆解镜头数</span>
                      <span className="font-mono text-fg tabular-nums">{bdMaxShots} 镜</span>
                    </div>
                    <Slider
                      min={3}
                      max={14}
                      step={1}
                      disabled={busy}
                      value={bdMaxShots}
                      onChange={setBdMaxShots}
                      ariaLabel="最大拆解镜头数"
                    />
                  </div>
                </div>

                <div className="space-y-1.5 rounded-[12px] border border-line bg-elevated p-3">
                  <span className="block text-[12px] font-medium text-fg">
                    复刻改编方向（选填）
                  </span>
                  <Textarea
                    rows={3}
                    disabled={busy}
                    value={bdAdaptationHint}
                    onChange={(e) => setBdAdaptationHint(e.target.value)}
                    placeholder="例如，将主角替换为 @林晚。留空按原片反推。"
                    className="resize-none text-[12px]"
                  />
                </div>
              </div>
            )}

            {activeTool === 'breakdown' && bdResult && (
              <div className="space-y-3">
                {/* Breakdown Result Top Strip */}
                <div className="flex items-center justify-between gap-2">
                  <span className="text-[13px] font-semibold text-fg">拉片拆解清单</span>
                  <Button
                    variant="ghost"
                    size="sm"
                    disabled={busy}
                    onClick={() => {
                      previewStopAtRef.current = null;
                      setPreviewingSegment(false);
                      setBdResult(null);
                      setBdShots([]);
                      setBdSelectedIndices([]);
                      setBdExpandedIndex(null);
                      setBdActiveShotIndex(null);
                    }}
                    icon={<RotateCcw className="h-3 w-3" />}
                    className="h-7 px-2 text-[11px]"
                  >
                    重新配置
                  </Button>
                </div>

                {/* Global Cinematography Summary Card */}
                {(bdResult.summary.pacing ||
                  bdResult.summary.visual_style ||
                  bdResult.summary.audio_bgm) && (
                  <div className="space-y-1 rounded-[10px] border border-line bg-elevated p-2.5 text-[11px] leading-relaxed">
                    {bdResult.summary.pacing && (
                      <div>
                        <span className="font-semibold text-fg">节奏钩子：</span>
                        <span className="text-fg-muted">{bdResult.summary.pacing}</span>
                      </div>
                    )}
                    {bdResult.summary.visual_style && (
                      <div>
                        <span className="font-semibold text-fg">光影色调：</span>
                        <span className="text-fg-muted">{bdResult.summary.visual_style}</span>
                      </div>
                    )}
                    {bdResult.summary.audio_bgm && (
                      <div>
                        <span className="font-semibold text-fg">声音设计：</span>
                        <span className="text-fg-muted">{bdResult.summary.audio_bgm}</span>
                      </div>
                    )}
                  </div>
                )}

                {/* Select All / Shot Counter Bar */}
                <div className="flex items-center justify-between text-[11px]">
                  <span className="font-medium text-fg-muted tabular-nums">
                    已勾选 {chosenBdShots.length} / {bdShots.length} 镜铺入画布
                  </span>
                  <button
                    type="button"
                    disabled={busy}
                    onClick={() =>
                      setBdSelectedIndices(
                        chosenBdShots.length === bdShots.length
                          ? []
                          : bdShots.map((s) => s.index),
                      )
                    }
                    className="font-medium text-accent hover:underline cursor-pointer"
                  >
                    {chosenBdShots.length === bdShots.length ? '取消全选' : '全选所有镜头'}
                  </button>
                </div>

                {/* Per-Shot Interactive Cards */}
                <div className="space-y-2">
                  {bdShots.map((shot) => {
                    const isChecked = bdSelectedIndices.includes(shot.index);
                    const isExpanded = bdExpandedIndex === shot.index;
                    const isPlayingThis = bdActiveShotIndex === shot.index;
                    return (
                      <div
                        key={shot.index}
                        className={`rounded-[11px] border p-2.5 transition-colors ${
                          isPlayingThis
                            ? 'border-accent/60 bg-elevated shadow-lm-sm'
                            : 'border-line bg-elevated/80 hover:border-line-strong'
                        } ${!isChecked ? 'opacity-55' : ''}`}
                      >
                        <div className="flex items-start gap-2.5">
                          {/* Extracted Crisp First-Frame Thumbnail (click to seek & play) */}
                          <button
                            type="button"
                            disabled={busy}
                            onClick={() => handleSeekAndPlayShot(shot)}
                            title="点击在左侧播放器定位预演该镜头"
                            className="group/thumb relative h-[60px] w-[92px] shrink-0 overflow-hidden rounded-[7px] border border-line bg-black cursor-pointer"
                          >
                            <img
                              src={shot.thumbnail_url || shot.first_frame_url}
                              alt={shot.title}
                              className="h-full w-full object-cover"
                            />
                            <span className="absolute inset-0 flex items-center justify-center bg-black/35 opacity-0 transition-opacity group-hover/thumb:opacity-100">
                              <Play className="h-4 w-4 fill-white text-white" />
                            </span>
                            <span className="absolute bottom-1 left-1 rounded-[4px] bg-black/75 px-1 py-0.5 font-mono text-[9px] text-white tabular-nums">
                              {shot.duration_sec.toFixed(1)}s
                            </span>
                          </button>

                          {/* Right Metadata & Title */}
                          <div className="min-w-0 flex-1 space-y-1">
                            <div className="flex items-center justify-between gap-1.5">
                              <div className="flex min-w-0 items-center gap-1.5">
                                <Checkbox
                                  checked={isChecked}
                                  disabled={busy}
                                  onChange={() => handleToggleSelectBdShot(shot.index)}
                                />
                                <span className="shrink-0 font-mono text-[11px] font-semibold text-accent tabular-nums">
                                  镜{String(shot.index).padStart(2, '0')}
                                </span>
                                <input
                                  type="text"
                                  disabled={busy}
                                  value={shot.title}
                                  onChange={(e) =>
                                    handleUpdateBdShot(shot.index, { title: e.target.value })
                                  }
                                  className="min-w-0 flex-1 truncate rounded-[5px] border border-transparent bg-transparent px-1 py-0.5 text-[12px] font-semibold text-fg outline-none hover:border-line focus:border-accent focus:bg-control"
                                />
                              </div>
                              <span className="shrink-0 font-mono text-[10px] text-fg-faint tabular-nums">
                                {formatTimecode(shot.start_sec)}–{formatTimecode(shot.end_sec)}
                              </span>
                            </div>

                            <div className="flex flex-wrap items-center gap-1 text-[10px]">
                              <span className="rounded-[4px] border border-line bg-control px-1.5 py-0.5 text-fg-muted">
                                {shot.shot_scale}
                              </span>
                              <span className="rounded-[4px] border border-line bg-control px-1.5 py-0.5 text-fg-muted">
                                {shot.camera_angle}
                              </span>
                              <span className="rounded-[4px] border border-line bg-control px-1.5 py-0.5 text-fg-muted">
                                {shot.camera_movement}
                              </span>
                              {shot.cut_type === 'soft' && (
                                <span className="rounded-[4px] border border-accent/30 bg-accent-soft px-1.5 py-0.5 text-accent">
                                  叠化/节拍
                                </span>
                              )}
                            </div>

                            {shot.action_desc && (
                              <p className="line-clamp-2 text-[11px] leading-snug text-fg-muted">
                                {shot.action_desc}
                              </p>
                            )}
                          </div>
                        </div>

                        {/* Toggle Editable Reverse Prompts */}
                        <div className="mt-2 flex items-center justify-between gap-2 border-t border-line/60 pt-1.5 text-[11px]">
                          {shot.audio_dialogue && (
                            <span className="min-w-0 truncate text-fg-faint">
                              🎙 {shot.audio_dialogue}
                            </span>
                          )}
                          <button
                            type="button"
                            disabled={busy}
                            onClick={() =>
                              setBdExpandedIndex(isExpanded ? null : shot.index)
                            }
                            className="ml-auto inline-flex shrink-0 items-center gap-0.5 font-medium text-fg-muted hover:text-fg cursor-pointer"
                          >
                            <span>{isExpanded ? '收起复刻词' : '微调复刻词'}</span>
                            {isExpanded ? (
                              <ChevronUp className="h-3 w-3" />
                            ) : (
                              <ChevronDown className="h-3 w-3" />
                            )}
                          </button>
                        </div>

                        {isExpanded && (
                          <div className="mt-2 space-y-2 border-t border-line pt-2">
                            <div className="space-y-1">
                              <span className="block text-[11px] font-medium text-fg-muted">
                                复刻首帧生图词（Seedream）
                              </span>
                              <Textarea
                                rows={2}
                                disabled={busy}
                                value={shot.image_prompt}
                                onChange={(e) =>
                                  handleUpdateBdShot(shot.index, {
                                    image_prompt: e.target.value,
                                  })
                                }
                                className="resize-none text-[11px]"
                              />
                            </div>
                            <div className="space-y-1">
                              <span className="block text-[11px] font-medium text-fg-muted">
                                复刻动态运镜词（Seedance）
                              </span>
                              <Textarea
                                rows={2}
                                disabled={busy}
                                value={shot.video_prompt}
                                onChange={(e) =>
                                  handleUpdateBdShot(shot.index, {
                                    video_prompt: e.target.value,
                                  })
                                }
                                className="resize-none text-[11px]"
                              />
                            </div>
                          </div>
                        )}
                      </div>
                    );
                  })}
                </div>

                {/* Canvas Materialization Switches */}
                <div className="space-y-2 rounded-[11px] border border-line bg-elevated p-3">
                  <div className="text-[12px] font-semibold text-fg">铺入画布结构配置</div>

                  <div className="flex items-center justify-between gap-3">
                    <span className="text-[12px] text-fg-muted">生成全片视听总纲卡</span>
                    <Switch
                      size="sm"
                      disabled={busy}
                      checked={bdIncludeSummaryCard}
                      onChange={setBdIncludeSummaryCard}
                      ariaLabel="生成全片视听总纲卡"
                    />
                  </div>

                  <div className="flex items-center justify-between gap-3">
                    <span className="inline-flex min-w-0 items-center gap-1 text-[12px] font-medium text-fg">
                      <span className="truncate">同步铺设「复刻首帧 → 复刻镜头」待出片骨架</span>
                      <HelpTip
                        label="预填反推提示词并自动连好首帧槽位，不立即扣费生成"
                        ariaLabel="复刻流水线骨架说明"
                      />
                    </span>
                    <Switch
                      size="sm"
                      disabled={busy}
                      checked={bdIncludeReplication}
                      onChange={setBdIncludeReplication}
                      ariaLabel="同步铺设复刻流水线骨架"
                    />
                  </div>

                  {bdIncludeReplication && (
                    <div className="flex items-center justify-between gap-3 border-t border-line/60 pt-2">
                      <span className="inline-flex min-w-0 items-center gap-1 text-[12px] text-fg-muted">
                        <span className="truncate">将原片首帧连入复刻首帧作为构图参考</span>
                        <HelpTip
                          label="同主体复刻可开启；换主角/换产品时建议关闭以免原片人脸串色"
                          ariaLabel="构图参考连线说明"
                        />
                      </span>
                      <Switch
                        size="sm"
                        disabled={busy}
                        checked={bdConnectOrigFrame}
                        onChange={setBdConnectOrigFrame}
                        ariaLabel="将原片首帧连入复刻首帧作为构图参考"
                      />
                    </div>
                  )}

                  <div className="flex items-center justify-between gap-3 border-t border-line/60 pt-2">
                    <span className="text-[12px] text-fg-muted">
                      同时切出每镜独立原片视频片段
                    </span>
                    <Switch
                      size="sm"
                      disabled={busy}
                      checked={bdExtractClips}
                      onChange={setBdExtractClips}
                      ariaLabel="同时切出每镜独立原片视频片段"
                    />
                  </div>
                </div>
              </div>
            )}

            {activeTool === 'trim' && (
              <div className="space-y-3">
                <div className="flex items-center justify-between gap-2">
                  <span className="text-[14px] font-semibold text-fg">
                    修剪与字幕
                  </span>
                  <Badge tone="ok">无模型费</Badge>
                </div>

                {!isRealVideo ? <p role="status" className="text-caption text-fg-muted">只有预览图，无法剪辑。请先生成或上传视频。</p>
                  : activeNode.data.locked && <p role="status" className="text-caption text-fg-muted">解锁后可修剪或切分。</p>}
                {!validRange && <p role="status" className="text-caption text-warn">选段至少需要 0.2 秒。</p>}
                {/* Trim In / Out Range + Segment Preview */}
                <div className="space-y-2.5 rounded-[12px] border border-line bg-elevated p-3">
                  <div className="flex items-center justify-between gap-2 text-[11px]">
                    <span className="font-medium text-fg-muted tabular-nums">
                      {knownDuration ? '选段' : '暂估选段'} {clipSeconds(selectedSegmentDur)}s · 全片 {clipSeconds(videoDuration)}s
                    </span>
                    {isRealVideo && (
                      <Button
                        variant="secondary"
                        size="sm"
                        disabled={busy}
                        onClick={handlePreviewSegment}
                        icon={
                          previewingSegment ? (
                            <Pause className="h-3 w-3 fill-current" />
                          ) : (
                            <Play className="h-3 w-3 fill-current" />
                          )
                        }
                        className="h-6 px-2 text-[11px]"
                      >
                        {previewingSegment ? '停止预览' : '预览选段'}
                      </Button>
                    )}
                  </div>

                  <div className="space-y-1">
                    <fieldset key={source.key} disabled={busy} className="text-caption text-fg-muted">
                      <TimeInput name="入点" value={inSec} min={0} max={Math.max(0, outSec - trimMinGap)} set={setInSec} />
                    </fieldset>
                    <Slider
                      min={0}
                      max={trimSliderMax}
                      step={0.001}
                      disabled={busy}
                      value={Math.max(0, Math.min(inSec, Math.max(0, outSec - trimMinGap)))}
                      onChange={(v) =>
                        setInSec(Math.max(0, Math.min(v, outSec - trimMinGap)))
                      }
                      ariaLabel="入点"
                    />
                  </div>

                  <div className="space-y-1">
                    <fieldset key={source.key} disabled={busy} className="text-caption text-fg-muted">
                      <TimeInput name="出点" value={outSec} min={Math.min(trimSliderMax, inSec + trimMinGap)} max={trimSliderMax} set={setOutSec} />
                    </fieldset>
                    <Slider
                      min={0}
                      max={trimSliderMax}
                      step={0.001}
                      disabled={busy}
                      value={Math.min(trimSliderMax, Math.max(inSec + trimMinGap, outSec))}
                      onChange={(v) =>
                        setOutSec(Math.min(trimSliderMax, Math.max(inSec + trimMinGap, v)))
                      }
                      ariaLabel="出点"
                    />
                  </div>

                  <div className="border-t border-line/70 pt-2">
                    <Button
                      variant="secondary"
                      size="sm"
                      loading={busyAction === 'extract_audio'}
                      disabled={busy || !canEditActiveCanvas || !isRealVideo || !validRange || activeNode.data.output?.has_audio === false}
                      onClick={() => void handleExtractAudioTrack()}
                      icon={<AudioLines className="h-3.5 w-3.5" />}
                      className="w-full"
                    >
                      {activeNode.data.output?.has_audio === false ? '原片无音轨，无法提取' : '提取选段音轨 (WAV)'}
                    </Button>
                  </div>
                </div>

                {/* Multi-Segment FFmpeg Split */}
                <div className="space-y-2.5 rounded-[12px] border border-line bg-elevated p-3">
                  <div className="flex items-center justify-between gap-2">
                    <span className="text-[12px] font-semibold text-fg">多段镜头切分</span>
                    <SegmentedControl
                      kind="radio" ariaLabel="分段数量"
                      size="sm"
                      value={String(splitCount) as '2' | '3' | '4'}
                      onChange={(v) => {
                        if (!busy) setSplitCount(Number(v) as 2 | '3' | 4 as 2 | 3 | 4);
                      }}
                      options={[
                        { value: '2', label: '2 段' },
                        { value: '3', label: '3 段' },
                        { value: '4', label: '4 段' },
                      ]}
                    />
                  </div>
                  <Button
                    variant="secondary"
                    size="sm"
                    loading={busyAction === 'split'}
                    disabled={busy || !canClip}
                    onClick={() => void handleSmartSceneSplit()}
                    icon={<Film className="h-3.5 w-3.5" />}
                    className="w-full tabular-nums"
                  >
                    将全片切分为 {splitCount} 段
                  </Button>
                </div>

                {/* Canvas Subtitle Burn Selector + Standalone Action */}
                <div className="space-y-2 rounded-[12px] border border-line bg-elevated p-3">
                  <label className="block space-y-1.5 text-caption text-fg">
                    <span className="flex items-center gap-1.5 font-semibold">
                      <Captions className="h-3.5 w-3.5 text-fg-muted" />字幕
                    </span>
                    <select aria-label="画布字幕" value={staleSubtitle ? '__changed' : selectedSubtitleNodeId}
                      disabled={busy || !isRealVideo}
                      onChange={e => {
                        const id = e.target.value;
                        setSubtitle(id ? { id, text: captionText(subtitleTextNodes.find(n => n.id === id)) } : undefined);
                      }}
                      className="min-h-9 w-full rounded-[8px] border border-line bg-control px-2.5 text-fg">
                      {staleSubtitle && <option value="__changed" disabled>字幕已变化</option>}
                      <option value="">不添加字幕</option>
                      {subtitleTextNodes.map(tn =>
                        <option key={tn.id} value={tn.id}>
                          {nodeLabel(nodes, tn, copy)}
                        </option>)}
                    </select>
                  </label>
                  {staleSubtitle && <p role="alert" className="text-caption text-fg">字幕已修改或移除，请重新选择。</p>}
                  {subtitle && !staleSubtitle && isRealVideo && !source.pending && open &&
                    <SubtitleProof key={JSON.stringify([activeNode.id, source.key, subtitle, inSec, outSec])}
                      nodeId={activeNode.id} payload={trimOptions} video={videoRef} busy={busy} onPosition={setSubtitlePosition} />}
                  {subtitle && hasTrim && <Button
                    variant="secondary"
                    size="sm"
                    loading={busyAction === 'burn_subtitles'}
                    disabled={busy || !canClip || staleSubtitle || !selectedSubtitleNodeId}
                    onClick={() => void handleBurnSubtitlesOnly()}
                    icon={<Captions className="h-3.5 w-3.5" />}
                    className="w-full"
                  >
                    导出全片字幕副本
                  </Button>}
                </div>
              </div>
            )}

            {activeTool === 'retake' && (
              <div className="space-y-3.5">
                <div className="text-[14px] font-semibold text-fg">重拍与延长</div>

                {!hasNativeVideoEditProvider && (
                  <div className="rounded-[10px] border border-warn/35 bg-warn/10 p-3 text-[12px] leading-relaxed text-warn">
                    <div className="flex items-start gap-1.5">
                      <AlertCircle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
                      <div>
                        <div>
                          {VIDEO_RETAKE_PREPEND_PROVIDER_HINT}；「片尾延长」可自动提取尾帧使用当前已配置模型接续生成。
                        </div>
                        <button
                          type="button"
                          onClick={() => openSettingsModal(true, 'providers', undefined, editSetupModel)}
                          className="mt-1 font-semibold text-accent hover:underline cursor-pointer"
                        >
                          前往设置配置 API Key →
                        </button>
                      </div>
                    </div>
                  </div>
                )}

                <div className="space-y-1.5">
                  <span className="block text-[12px] text-fg-muted">机位运动方式</span>
                  <div className="grid grid-cols-2 gap-1.5">
                    {['保持不变', '固定机位', '切换视角', '平滑推进', '环绕摇镜'].map((m) => (
                      <Chip
                        key={m}
                        active={cameraMove === m}
                        onClick={() => setCameraMove(m)}
                        className="justify-center"
                      >
                        {m}
                      </Chip>
                    ))}
                  </div>
                </div>

                <div className="space-y-1.5">
                  <span className="block text-[12px] text-fg-muted">景别预设</span>
                  <SegmentedControl
                    kind="radio" ariaLabel="景别预设"
                    size="sm"
                    fullWidth
                    value={shotScale}
                    onChange={setShotScale}
                    options={[
                      { value: '特写', label: '特写' },
                      { value: '近景', label: '近景' },
                      { value: '中景', label: '中景' },
                      { value: '全景', label: '全景' },
                    ]}
                  />
                </div>

                <div className="space-y-2 border-t border-line pt-3">
                  <div className="text-[12px] font-semibold text-fg">
                    延长镜头（前置 / 后置生成）
                  </div>
                  <Input
                    type="text"
                    value={extendPrompt}
                    onChange={(e) => setExtendPrompt(e.target.value)}
                    placeholder="延长部分的动作（可选）"
                  />
                  <div className="grid grid-cols-2 gap-2">
                    <Button
                      variant="secondary"
                      size="sm"
                      disabled={busy || !canEditActiveCanvas || !hasNativeVideoEditProvider}
                      title={
                        !hasNativeVideoEditProvider
                          ? VIDEO_RETAKE_PREPEND_PROVIDER_HINT
                          : undefined
                      }
                      onClick={() => handleExtendShot('prepend')}
                    >
                      ← 片头延长
                    </Button>
                    <Button
                      variant="secondary"
                      size="sm"
                      disabled={
                        busy ||
                        !canEditActiveCanvas ||
                        (!hasNativeVideoEditProvider && !hasAnyConfiguredI2vVideoProvider)
                      }
                      onClick={() => handleExtendShot('append')}
                    >
                      片尾延长 →
                    </Button>
                  </div>
                </div>
              </div>
            )}

            {(activeTool === 'replace' || activeTool === 'erase') && (
              <div className="space-y-3.5">
                <div className="text-[14px] font-semibold text-fg">
                  {activeTool === 'replace' ? '视频主体/元素替换' : '视频杂物/主体删除'}
                </div>

                {!hasNativeVideoEditProvider && (
                  <div className="rounded-[10px] border border-warn/35 bg-warn/10 p-3 text-[12px] leading-relaxed text-warn">
                    <div className="flex items-start gap-1.5">
                      <AlertCircle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
                      <div>
                        <div>{VIDEO_REPLACE_ERASE_PROVIDER_HINT}</div>
                        <button
                          type="button"
                          onClick={() => openSettingsModal(true, 'providers', undefined, editSetupModel)}
                          className="mt-1 font-semibold text-accent hover:underline cursor-pointer"
                        >
                          前往设置配置 API Key →
                        </button>
                      </div>
                    </div>
                  </div>
                )}

                <div className="space-y-1">
                  <span className="block text-[12px] text-fg-muted">
                    {activeTool === 'replace' ? '原视频中被替换的对象' : '需要删除的目标对象'}
                  </span>
                  <Textarea
                    rows={activeTool === 'replace' ? 2 : 3}
                    value={targetDesc}
                    onChange={(e) => setTargetDesc(e.target.value)}
                    placeholder={
                      activeTool === 'replace'
                        ? '例如：桌上的白色水杯、主角手中的黑伞...'
                        : '例如：背景中路过的行人、画面角落的杂物...'
                    }
                    className="resize-none"
                  />
                </div>

                {activeTool === 'replace' && (
                  <>
                    <div className="space-y-1">
                      <span className="block text-[12px] text-fg-muted">
                        参考图片（可选）
                      </span>
                      <select
                        value={selectedRefImageNode ? selectedRefImageNode.id : ''}
                        onChange={(e) => setRefImageNodeId(e.target.value)}
                        className="h-8 w-full rounded-[8px] border border-line bg-control px-2.5 text-[12px] text-fg outline-none focus:border-accent"
                      >
                        <option value="">不指定额外图片节点（纯文字描述替换）</option>
                        {imageNodes.map((im) => (
                          <option key={im.id} value={im.id}>
                            {nodeLabel(nodes, im, copy)}
                          </option>
                        ))}
                      </select>
                    </div>

                    {!selectedRefImageNode && (
                      <div className="space-y-1">
                        <span className="block text-[12px] text-fg-muted">
                          替换为的新主体描述
                        </span>
                        <Textarea
                          rows={2}
                          value={replaceDesc}
                          onChange={(e) => setReplaceDesc(e.target.value)}
                          placeholder="例如，深红色长柄伞"
                          className="resize-none"
                        />
                      </div>
                    )}
                  </>
                )}
              </div>
            )}

            {/* Sticky Primary CTA Footer */}
            <div className="lm-studio-actions sticky bottom-0 mt-4 space-y-2 border-t border-line bg-panel pt-3 pb-5">
              {busy && busyMessage && (
                <div className="flex items-center gap-2 rounded-[8px] border border-line bg-control px-3 py-2 text-[12px] font-medium text-fg">
                  <Loader2 className="h-3.5 w-3.5 shrink-0 animate-spin text-accent" />
                  <span>{busyMessage}</span>
                </div>
              )}

              {canEditActiveCanvas && activeTool !== 'trim' && (activeTool !== 'breakdown' || !bdResult) && (
                <p className="text-caption text-fg-muted">
                  {activeTool === 'breakdown' ? 'AI 拉片可能产生模型费用。' : '生成新视频 · 按模型用量计费'}
                </p>
              )}
              {activeTool === 'breakdown' && !bdResult && (
                <Button
                  variant="primary"
                  loading={busyAction === 'breakdown_analyze'}
                  disabled={busy || !canEditActiveCanvas || !isRealVideo}
                  onClick={() => void handleAnalyzeVideoBreakdown()}
                  icon={<Clapperboard className="h-3.5 w-3.5" />}
                  className="w-full"
                >
                  开始智能拉片拆解
                </Button>
              )}

              {activeTool === 'breakdown' && bdResult && (
                <Button
                  variant="primary"
                  loading={busyAction === 'breakdown_apply'}
                  disabled={busy || !canEditActiveCanvas || chosenBdShots.length === 0}
                  onClick={() => void handleApplyVideoBreakdown()}
                  icon={<Sparkles className="h-3.5 w-3.5" />}
                  className="w-full tabular-nums"
                >
                  写入画布 · {chosenBdShots.length} 镜
                </Button>
              )}

              {activeTool === 'trim' && <>
                {activeNode.data.output?.audio_mismatch && <p role="status" className="text-caption text-warn">{copy('视频仍含声音', '影片仍有聲音', 'This video still contains sound')}</p>}
                {activeNode.data.output?.has_audio !== false && <Button
                  disabled={busy || !canClip || !validRange || staleSubtitle}
                  onClick={() => void handleExportTrimmed(true)} className="w-full"
                >{copy('导出无音轨副本', '匯出無音軌副本', 'Export without audio')}</Button>}
                <p className="text-caption text-fg-muted tabular-nums">
                  MP4 · 约 {clipSeconds(selectedSegmentDur)}s · 重新编码，保留原片
                </p>
                <Button
                  variant="primary"
                  loading={busyAction === 'trim' || (!hasTrim && busyAction === 'burn_subtitles')}
                  disabled={busy || !canClip || !validRange || staleSubtitle}
                  onClick={() => void (subtitle && !hasTrim ? handleBurnSubtitlesOnly() : handleExportTrimmed())}
                  icon={<Scissors className="h-3.5 w-3.5" />}
                  className="w-full"
                >
                  {!subtitle ? '导出修剪副本' : hasTrim ? '导出带字幕的修剪副本' : '导出全片字幕副本'}
                </Button>
              </>}

              {activeTool === 'retake' && (
                <Button
                  variant="primary"
                  disabled={busy || !canEditActiveCanvas || !hasNativeVideoEditProvider}
                  title={
                    !hasNativeVideoEditProvider ? VIDEO_RETAKE_PREPEND_PROVIDER_HINT : undefined
                  }
                  onClick={handleCameraRetake}
                  icon={<Camera className="h-3.5 w-3.5" />}
                  className="w-full"
                >
                  按新机位重拍镜头
                </Button>
              )}

              {(activeTool === 'replace' || activeTool === 'erase') && (
                <Button
                  variant="primary"
                  disabled={
                    busy ||
                    !canEditActiveCanvas ||
                    !hasNativeVideoEditProvider ||
                    !targetDesc.trim() ||
                    (activeTool === 'replace' && !selectedRefImageNode && !replaceDesc.trim())
                  }
                  title={!hasNativeVideoEditProvider ? VIDEO_REPLACE_ERASE_PROVIDER_HINT : undefined}
                  onClick={handleReplaceOrErase}
                  icon={<Sparkles className="h-3.5 w-3.5" />}
                  className="w-full"
                >
                  {activeTool === 'replace' ? '生成替换视频' : '生成移除后的视频'}
                </Button>
              )}

              {!canEditActiveCanvas && (
                <div className="text-[11px] leading-relaxed text-fg-faint">
                  只读画布，需编辑权限才能导出或生成。
                </div>
              )}
            </div>
          </div>
        </StudioFrame>
      </div>
    </div>,
    document.body,
  );
}
