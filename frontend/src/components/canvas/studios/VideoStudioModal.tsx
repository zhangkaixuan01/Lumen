import { useEffect, useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import {
  Camera,
  Captions,
  Eraser,
  Film,
  ImagePlus,
  Loader2,
  Pause,
  Play,
  Scissors,
  Sparkles,
  Wand2,
  X,
} from 'lucide-react';
import {
  Badge,
  Button,
  Chip,
  IconButton,
  Input,
  SegmentedControl,
  type SegmentedOption,
  Slider,
  Textarea,
} from '@/components/ui';
import { useEscapeLayer } from '@/hooks/useEscapeLayer';
import { usePresence } from '@/hooks/usePresence';
import {
  clipVideoNodeApi,
  executeNodeDirect,
  fetchCanvasDetail,
  type NodeVideoClipResponse,
  uploadAssetFile,
} from '@/lib/api';
import { LAYERS } from '@/lib/layers';
import { captureVideoFrameToFile } from '@/lib/mediaTools';
import {
  flushPendingNodeMutations,
  runWithoutTemporalHistory,
  useCanvasStore,
} from '@/store/useCanvasStore';
import { useRuntimeStore, type VideoStudioTool } from '@/store/useRuntimeStore';
import type { LumenMediaNode, LumenNode } from '@/types/canvas';

const EMPTY_NODES: LumenNode[] = [];

const VIDEO_TOOL_OPTIONS: SegmentedOption<VideoStudioTool>[] = [
  { value: 'trim', label: '剪辑与截帧', icon: <Scissors className="h-3.5 w-3.5" /> },
  { value: 'retake', label: '镜头重拍 / 延长', icon: <Camera className="h-3.5 w-3.5" /> },
  { value: 'replace', label: '视频替换', icon: <Wand2 className="h-3.5 w-3.5" /> },
  { value: 'erase', label: '视频移除', icon: <Eraser className="h-3.5 w-3.5" /> },
];

function isSubtitleLikeNode(n: LumenMediaNode): boolean {
  const title = (n.data.title || '').trim();
  const body = (n.data.output?.text || n.data.prompt || '').trim();
  return title.includes('字幕') || body.includes('-->') || body.includes('字幕');
}

export function VideoStudioModal() {
  const nodeId = useRuntimeStore((s) => s.videoStudioNodeId);
  const activeTool = useRuntimeStore((s) => s.videoStudioTool);
  const openVideoStudio = useRuntimeStore((s) => s.openVideoStudio);
  const setNodeRuntime = useRuntimeStore((s) => s.setNodeRuntime);
  const setComposerBanner = useRuntimeStore((s) => s.setComposerBanner);
  const showToast = useRuntimeStore((s) => s.showToast);
  const pulseFlashingNodes = useRuntimeStore((s) => s.pulseFlashingNodes);
  const pulseHighlightNode = useRuntimeStore((s) => s.pulseHighlightNode);
  const requestViewportFocus = useRuntimeStore((s) => s.requestViewportFocus);

  const activeCanvasId = useCanvasStore((s) => s.activeCanvasId);
  const canEditActiveCanvas = useCanvasStore((s) => s.canEditActiveCanvas);
  const nodes = useCanvasStore((s) => (nodeId ? s.nodes : EMPTY_NODES));
  const addNode = useCanvasStore((s) => s.addNode);
  const onConnect = useCanvasStore((s) => s.onConnect);
  const branchDownstreamNode = useCanvasStore((s) => s.branchDownstreamNode);
  const branchUpstreamNode = useCanvasStore((s) => s.branchUpstreamNode);
  const updateNodeData = useCanvasStore((s) => s.updateNodeData);
  const upsertServerNodesAndEdges = useCanvasStore((s) => s.upsertServerNodesAndEdges);

  const videoRef = useRef<HTMLVideoElement | null>(null);
  const backdropPointerDownRef = useRef(false);
  const metadataLoadedNodeRef = useRef<string | null>(null);
  const previewStopAtRef = useRef<number | null>(null);

  const [busy, setBusy] = useState(false);
  const [busyMessage, setBusyMessage] = useState('');

  // Trim / Split / Subtitle Burn state
  const [videoDuration, setVideoDuration] = useState(15);
  const [inSec, setInSec] = useState(0);
  const [outSec, setOutSec] = useState(5);
  const [previewingSegment, setPreviewingSegment] = useState(false);
  const [splitCount, setSplitCount] = useState<2 | 3 | 4>(3);
  const [selectedSubtitleNodeId, setSelectedSubtitleNodeId] = useState<string>('');

  // Retake / Extend state
  const [cameraMove, setCameraMove] = useState('平滑推进');
  const [shotScale, setShotScale] = useState('中景');
  const [extendPrompt, setExtendPrompt] = useState('');

  // Replace / Erase state
  const [targetDesc, setTargetDesc] = useState('');
  const [refImageNodeId, setRefImageNodeId] = useState<string>('');

  const node = nodes.find(
    (n): n is LumenMediaNode =>
      n.id === nodeId && n.type === 'mediaNode' && n.data.modality === 'video',
  );
  const videoUrl = node?.data.output?.url || node?.data.output?.thumbnail_url || '';
  const open = Boolean(node && videoUrl);
  const isOpen = open;
  const presence = usePresence(open, 200);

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
    metadataLoadedNodeRef.current = null;
    previewStopAtRef.current = null;
    const curNode = useCanvasStore
      .getState()
      .nodes.find(
        (n): n is LumenMediaNode =>
          n.id === nodeId && n.type === 'mediaNode' && n.data.modality === 'video',
      );
    const fallbackDur = Math.max(
      1,
      Number(curNode?.data.output?.duration ?? curNode?.data.params?.duration ?? 5),
    );
    const roundedDur = Math.max(0.5, Math.round(fallbackDur * 10) / 10);
    setBusy(false);
    setBusyMessage('');
    setVideoDuration(roundedDur);
    setInSec(0);
    setOutSec(roundedDur);
    setPreviewingSegment(false);
    setSplitCount(3);
    setSelectedSubtitleNodeId('');
    setCameraMove('平滑推进');
    setShotScale('中景');
    setExtendPrompt('');
    setTargetDesc('');
    setRefImageNodeId('');
  }, [open, nodeId]);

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

  const activeNode = node ?? lastNodeRef.current;
  const activeVideoUrl = videoUrl || lastUrlRef.current;

  if (!presence.mounted || !activeNode || !activeVideoUrl || typeof document === 'undefined') {
    return null;
  }

  const isRealVideo =
    Boolean(activeNode.data.output?.mime_type?.startsWith('video/')) ||
    /^blob:/i.test(activeVideoUrl) ||
    /\.(mp4|mov|webm|m4v)(\?|$)/i.test(activeVideoUrl);

  const imageNodes = nodes.filter(
    (n): n is LumenMediaNode =>
      n.id !== nodeId &&
      n.type === 'mediaNode' &&
      n.data.modality === 'image' &&
      Boolean(n.data.output?.url),
  );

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

  const finalizeVideoClipSuccess = async (res: NodeVideoClipResponse) => {
    if (activeCanvasId) {
      try {
        const detail = await fetchCanvasDetail(activeCanvasId);
        upsertServerNodesAndEdges(
          (detail.nodes ?? []) as unknown as Record<string, unknown>[],
          (detail.edges ?? []) as unknown as Record<string, unknown>[],
        );
      } catch {
        // SSE stream will also deliver node updates if available
      }
    }

    const createdNodeIds = (res.items ?? [])
      .map((it) => it.node_id)
      .filter((id): id is string => Boolean(id));

    for (const nid of createdNodeIds) {
      setNodeRuntime(nid, {
        status: 'done',
        progress: 100,
        lockedByAgent: false,
        message: '',
      });
    }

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

    const successText = '零模型消耗 · 已无损导出剪辑视频节点';
    showToast(successText, 'success');
    setComposerBanner({ kind: 'delivered', agentText: successText });
  };

  // Capture current, first, or last frame into a connected canvas image node
  const handleCaptureFrame = async (mode: 'current' | 'first' | 'last') => {
    if (!guardWritable() || busy) return;
    setBusy(true);
    setBusyMessage('正在提取高清视频帧...');
    try {
      const label = mode === 'first' ? '首帧截图' : mode === 'last' ? '尾帧截图' : '当前帧截图';
      const file = await captureVideoFrameToFile(
        activeVideoUrl,
        mode,
        videoRef.current,
        `${activeNode.id}_${mode}.png`,
      );
      const uploaded = await uploadAssetFile(file);
      const nid = addNode(
        'image',
        { x: activeNode.position.x + 320, y: activeNode.position.y + 40 },
        {
          title: `${activeNode.data.title} · ${label}`,
          executionMode: 'manual',
          prompt: `来自视频「${activeNode.data.title}」的${label}`,
          output: {
            url: uploaded.url,
            thumbnail_url: uploaded.thumbnail_url,
            active_version: 1,
            versions: [
              {
                version: 1,
                prompt: label,
                created_at: new Date().toISOString(),
                url: uploaded.url,
                thumbnail_url: uploaded.thumbnail_url,
              },
            ],
          },
        },
      );
      if (nid) {
        onConnect({ source: activeNode.id, target: nid, sourceHandle: null, targetHandle: null });
        setNodeRuntime(nid, { status: 'done', progress: 100 });
      }
      openVideoStudio(null);
      setComposerBanner({ kind: 'delivered', agentText: `已提取「${label}」为右侧新图片节点` });
    } catch (err) {
      setComposerBanner({
        kind: 'error',
        text: err instanceof Error ? err.message : '截取视频帧失败',
      });
    } finally {
      setBusy(false);
      setBusyMessage('');
    }
  };

  const runStudioDirect = (
    targetNodeId: string,
    titleText: string,
    promptText: string,
    paramsObj?: Record<string, unknown>,
  ) => {
    if (!targetNodeId) return;
    void (async () => {
      try {
        await updateNodeData(targetNodeId, {
          title: titleText,
          prompt: promptText,
          ...(paramsObj ? { params: paramsObj } : {}),
        });
        await flushPendingNodeMutations([targetNodeId]);
        await executeNodeDirect(targetNodeId, promptText, activeNode.data.model, paramsObj);
      } catch (err) {
        const msg = err instanceof Error ? err.message : '生成失败';
        setNodeRuntime(targetNodeId, { status: 'failed', progress: 0, message: msg });
        setComposerBanner({ kind: 'error', text: msg });
      }
    })();
  };

  const handleExportTrimmed = async () => {
    if (!guardWritable() || busy) return;
    const safeStart = Math.max(0, Math.min(inSec, Math.max(0, videoDuration - 0.2)));
    const safeEnd = Math.max(safeStart + 0.2, Math.min(outSec, videoDuration));
    setBusy(true);
    setBusyMessage(
      selectedSubtitleNodeId
        ? '正在无损修剪片段并压制画布字幕...'
        : '正在执行 FFmpeg 无损区间修剪...',
    );
    try {
      const res = await clipVideoNodeApi(activeNode.id, {
        mode: 'trim',
        start_sec: Number(safeStart.toFixed(2)),
        end_sec: Number(safeEnd.toFixed(2)),
        subtitle_node_id: selectedSubtitleNodeId || null,
        save_to_canvas: true,
      });
      await finalizeVideoClipSuccess(res);
    } catch (err) {
      const msg = err instanceof Error ? err.message : '导出修剪片段失败';
      showToast(msg, 'warning');
      setComposerBanner({ kind: 'error', text: msg });
    } finally {
      setBusy(false);
      setBusyMessage('');
    }
  };

  const handleSmartSceneSplit = async () => {
    if (!guardWritable() || busy) return;
    setBusy(true);
    setBusyMessage(`正在无损切分为 ${splitCount} 段分镜节点...`);
    try {
      const res = await clipVideoNodeApi(activeNode.id, {
        mode: 'split',
        split_count: splitCount,
        save_to_canvas: true,
      });
      await finalizeVideoClipSuccess(res);
    } catch (err) {
      const msg = err instanceof Error ? err.message : '视频分段切分失败';
      showToast(msg, 'warning');
      setComposerBanner({ kind: 'error', text: msg });
    } finally {
      setBusy(false);
      setBusyMessage('');
    }
  };

  const handleBurnSubtitlesOnly = async () => {
    if (!guardWritable() || busy || !selectedSubtitleNodeId) return;
    setBusy(true);
    setBusyMessage('正在将画布字幕压制烧录为成片...');
    try {
      const res = await clipVideoNodeApi(activeNode.id, {
        mode: 'burn_subtitles',
        subtitle_node_id: selectedSubtitleNodeId,
        save_to_canvas: true,
      });
      await finalizeVideoClipSuccess(res);
    } catch (err) {
      const msg = err instanceof Error ? err.message : '烧录字幕成片失败';
      showToast(msg, 'warning');
      setComposerBanner({ kind: 'error', text: msg });
    } finally {
      setBusy(false);
      setBusyMessage('');
    }
  };

  // Prepend upstream shot vs append downstream shot
  const handleExtendShot = (direction: 'prepend' | 'append') => {
    if (!guardWritable() || busy) return;
    const label = direction === 'prepend' ? '片头前置延长' : '片尾后置延长';
    const prompt = `${activeNode.data.prompt || activeNode.data.title} · [${label} 5s：${extendPrompt.trim() || '自然衔接动作与镜头运动'}]`;
    const newId =
      direction === 'prepend'
        ? branchUpstreamNode(activeNode.id, 'video')
        : branchDownstreamNode(activeNode.id, 'video');
    if (!newId) return;
    setNodeRuntime(newId, { status: 'generating', progress: 20, message: `${label}生成中...` });
    openVideoStudio(null);
    setComposerBanner({
      kind: 'delivered',
      agentText:
        direction === 'prepend'
          ? '已在原节点左侧创建相连的「片头延长」视频节点'
          : '已在原节点右侧创建相连的「片尾延长」视频节点',
    });
    runStudioDirect(newId, `${activeNode.data.title} · ${label}`, prompt, {
      ...(activeNode.data.params ?? {}),
      omni_reference_task_type: 'extend',
      duration: 5,
    });
  };

  const handleCameraRetake = () => {
    if (!guardWritable() || busy) return;
    const prompt = `${activeNode.data.prompt || activeNode.data.title} · [视频机位重拍：运镜=${cameraMove}，景别=${shotScale}，保持人物与环境一致]`;
    const newId = branchDownstreamNode(activeNode.id, 'video');
    if (!newId) return;
    setNodeRuntime(newId, { status: 'generating', progress: 20, message: '新机位重拍中...' });
    openVideoStudio(null);
    setComposerBanner({
      kind: 'delivered',
      agentText: `正在右侧生成「${cameraMove} · ${shotScale}」重拍视频`,
    });
    runStudioDirect(newId, `${activeNode.data.title} · ${cameraMove}`, prompt, activeNode.data.params);
  };

  const handleReplaceOrErase = () => {
    if (!guardWritable() || busy) return;
    const refNode = imageNodes.find((im) => im.id === refImageNodeId);
    const isErase = activeTool === 'erase';
    const label = isErase ? '视频物体移除' : '视频主体替换';
    const prompt = `${activeNode.data.prompt || activeNode.data.title} · [${label}：${targetDesc.trim() || (isErase ? '移除画面中多余杂物并自然补全背景' : '替换为指定参考主体并保持光影跟踪一致')}]`;
    const newId = branchDownstreamNode(activeNode.id, 'video');
    if (!newId) return;
    if (refNode) {
      onConnect({ source: refNode.id, target: newId, sourceHandle: null, targetHandle: null });
    }
    setNodeRuntime(newId, { status: 'generating', progress: 20, message: `${label}处理中...` });
    openVideoStudio(null);
    setComposerBanner({ kind: 'delivered', agentText: `正在右侧新节点执行「${label}」` });
    runStudioDirect(newId, `${activeNode.data.title} · ${label}`, prompt, {
      ...(activeNode.data.params ?? {}),
      omni_reference_task_type: 'edit',
      ...(refNode?.data.output?.url ? { reference_images: [refNode.data.output.url] } : {}),
    });
  };

  const syncVideoDurationElement = (el: HTMLVideoElement) => {
    const rawDur = el.duration;
    if (Number.isFinite(rawDur) && rawDur > 0) {
      const accurateDur = Math.max(0.5, Math.round(rawDur * 10) / 10);
      setVideoDuration(accurateDur);
      if (metadataLoadedNodeRef.current !== activeNode.id) {
        metadataLoadedNodeRef.current = activeNode.id;
        setInSec(0);
        setOutSec(accurateDur);
      } else {
        setInSec((prev) =>
          Math.max(0, Math.min(prev, Math.max(0, accurateDur - 0.3))),
        );
        setOutSec((prev) => Math.max(0.3, Math.min(prev, accurateDur)));
      }
    }
  };

  const selectedSegmentDur = Math.max(0.1, outSec - inSec);
  const trimSliderMax = Math.max(0.5, videoDuration);
  const trimMinGap = Math.min(0.3, Math.max(0.1, Number((trimSliderMax * 0.4).toFixed(1))));
  const specRatio = String(
    activeNode.data.output?.ratio || activeNode.data.params?.ratio || '',
  ).trim();

  return createPortal(
    <div
      role="dialog"
      aria-modal="true"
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
      className={`fixed inset-0 flex items-center justify-center p-3 transition-opacity duration-180 ease-[cubic-bezier(0.2,0.8,0.2,1)] ${
        presence.active
          ? 'bg-scrim opacity-100 backdrop-blur-[2px]'
          : 'pointer-events-none opacity-0'
      }`}
    >
      <div
        onClick={(e) => e.stopPropagation()}
        className={`flex max-h-[calc(100dvh-24px)] w-full max-w-4xl flex-col overflow-hidden rounded-[16px] border border-line-strong bg-shell text-fg shadow-lm-lg transition-[opacity,transform] duration-200 ease-[cubic-bezier(0.2,0.8,0.2,1)] ${
          presence.active ? 'scale-100 opacity-100' : 'scale-[0.98] opacity-0'
        }`}
      >
        {/* Top Header Bar */}
        <header className="flex h-12 shrink-0 items-center justify-between gap-3 border-b border-line px-4">
          {/* Left: Modality Dot + Source Node Title + Duration/Ratio Spec */}
          <div className="flex min-w-0 items-center gap-2">
            <span className="h-1.5 w-1.5 shrink-0 rounded-full bg-[var(--lm-mod-video)]" />
            <span className="max-w-[180px] truncate text-[13px] font-semibold text-fg">
              {activeNode.data.title || '视频节点'}
            </span>
            <Badge className="tabular-nums">
              {specRatio ? `${specRatio} · ` : ''}
              {videoDuration.toFixed(1)}s
            </Badge>
          </div>

          {/* Center: SegmentedControl switching studio tools */}
          <div className="min-w-0 overflow-x-auto">
            <SegmentedControl
              size="sm"
              options={VIDEO_TOOL_OPTIONS}
              value={activeTool}
              onChange={(nextTool) => {
                if (!busy) openVideoStudio(activeNode.id, nextTool);
              }}
            />
          </div>

          {/* Right: Close IconButton */}
          <IconButton
            disabled={busy}
            onClick={() => {
              if (!busy) openVideoStudio(null);
            }}
            aria-label="关闭视频工坊"
          >
            <X className="h-4 w-4" />
          </IconButton>
        </header>

        {/* Body */}
        <div className="grid min-h-0 flex-1 grid-cols-1 gap-4 overflow-y-auto p-4 md:grid-cols-[minmax(0,1fr)_332px] md:overflow-hidden">
          {/* Media Preview Well — dark studio backdrop preserved; NEVER unmount <video ref={videoRef}> when busy */}
          <div className="flex min-h-0 min-w-0 flex-col items-center justify-center overflow-hidden rounded-[12px] border border-line bg-[#0b0c0f] p-4 [color-scheme:dark]">
            {isRealVideo ? (
              <video
                ref={videoRef}
                src={activeVideoUrl}
                controls
                onLoadedMetadata={(e) => syncVideoDurationElement(e.currentTarget)}
                onDurationChange={(e) => syncVideoDurationElement(e.currentTarget)}
                onTimeUpdate={(e) => {
                  const stopAt = previewStopAtRef.current;
                  if (stopAt !== null && e.currentTarget.currentTime >= stopAt) {
                    e.currentTarget.pause();
                    try {
                      e.currentTarget.currentTime = inSec;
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

            {/* Quick Frame Capture Bar */}
            <div className="mt-3 flex flex-wrap items-center justify-center gap-2 text-white">
              <span className="text-[11px] text-white/60">快速截帧为图片节点：</span>
              {(
                [
                  { id: 'first', label: '截取首帧' },
                  { id: 'current', label: '截取当前帧' },
                  { id: 'last', label: '截取尾帧' },
                ] as const
              ).map((fc) => (
                <button
                  key={fc.id}
                  type="button"
                  disabled={busy || !canEditActiveCanvas}
                  onClick={() => void handleCaptureFrame(fc.id)}
                  className="inline-flex h-7 items-center gap-1.5 rounded-[8px] border border-white/14 bg-white/[0.06] px-2.5 text-[12px] font-medium text-white/90 transition-colors hover:bg-white/[0.12] disabled:pointer-events-none disabled:opacity-45 cursor-pointer"
                >
                  {busy ? (
                    <Loader2 className="h-3 w-3 animate-spin" />
                  ) : (
                    <ImagePlus className="h-3 w-3 text-white/75" />
                  )}
                  <span>{fc.label}</span>
                </button>
              ))}
            </div>
          </div>

          {/* Right Inspector Panel */}
          <div className="flex min-h-0 flex-col justify-between rounded-[12px] border border-line bg-panel px-4 pt-4 pb-0 md:overflow-y-auto">
            {activeTool === 'trim' && (
              <div className="space-y-3">
                <div>
                  <div className="flex items-center justify-between gap-2">
                    <span className="text-[14px] font-semibold text-fg">
                      FFmpeg 无损修剪与字幕压制
                    </span>
                    <Badge tone="ok">零模型消耗</Badge>
                  </div>
                  <p className="mt-1 text-[12px] leading-relaxed text-fg-muted">
                    精准截取入点至出点区间、按段均分镜头或压制画布 SRT/台词字幕。
                  </p>
                </div>

                {/* Trim In / Out Range + Segment Preview */}
                <div className="space-y-2.5 rounded-[12px] border border-line bg-elevated p-3">
                  <div className="flex items-center justify-between gap-2 text-[11px]">
                    <span className="font-medium text-fg-muted tabular-nums">
                      已选：{inSec.toFixed(1)}s – {outSec.toFixed(1)}s（{selectedSegmentDur.toFixed(1)}s / 共 {videoDuration.toFixed(1)}s）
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
                    <div className="flex items-center justify-between text-[11px] text-fg-muted">
                      <span>入点起点</span>
                      <span className="font-mono text-fg tabular-nums">{inSec.toFixed(1)}s</span>
                    </div>
                    <Slider
                      min={0}
                      max={trimSliderMax}
                      step={0.1}
                      disabled={busy}
                      value={Math.max(0, Math.min(inSec, Math.max(0, outSec - trimMinGap)))}
                      onChange={(v) =>
                        setInSec(
                          Number(
                            Math.max(0, Math.min(v, Math.max(0, outSec - trimMinGap))).toFixed(1),
                          ),
                        )
                      }
                      ariaLabel="入点起点"
                    />
                  </div>

                  <div className="space-y-1">
                    <div className="flex items-center justify-between text-[11px] text-fg-muted">
                      <span>出点终点</span>
                      <span className="font-mono text-fg tabular-nums">{outSec.toFixed(1)}s</span>
                    </div>
                    <Slider
                      min={0}
                      max={trimSliderMax}
                      step={0.1}
                      disabled={busy}
                      value={Math.min(trimSliderMax, Math.max(inSec + trimMinGap, outSec))}
                      onChange={(v) =>
                        setOutSec(
                          Number(
                            Math.min(trimSliderMax, Math.max(inSec + trimMinGap, v)).toFixed(1),
                          ),
                        )
                      }
                      ariaLabel="出点终点"
                    />
                  </div>
                </div>

                {/* Multi-Segment FFmpeg Split */}
                <div className="space-y-2.5 rounded-[12px] border border-line bg-elevated p-3">
                  <div className="flex items-center justify-between gap-2">
                    <span className="text-[12px] font-semibold text-fg">多段镜头切分</span>
                    <SegmentedControl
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
                    disabled={busy || !canEditActiveCanvas}
                    onClick={() => void handleSmartSceneSplit()}
                    icon={<Film className="h-3.5 w-3.5" />}
                    className="w-full tabular-nums"
                  >
                    按 {splitCount} 段切分为独立视频节点
                  </Button>
                </div>

                {/* Canvas Subtitle Burn Selector + Standalone Action */}
                <div className="space-y-2 rounded-[12px] border border-line bg-elevated p-3">
                  <label className="flex items-center gap-1.5 text-[12px] font-semibold text-fg">
                    <Captions className="h-3.5 w-3.5 text-fg-muted" />
                    <span>压制画布字幕节点 (SRT/台词)</span>
                  </label>
                  <select
                    value={selectedSubtitleNodeId}
                    disabled={busy}
                    onChange={(e) => setSelectedSubtitleNodeId(e.target.value)}
                    className="h-8 w-full rounded-[8px] border border-line bg-control px-2.5 text-[12px] text-fg outline-none focus:border-accent"
                  >
                    <option value="">不压制外挂字幕（可选）</option>
                    {subtitleTextNodes.map((tn) => {
                      const subLike = isSubtitleLikeNode(tn);
                      return (
                        <option key={tn.id} value={tn.id}>
                          {subLike ? `[字幕] ${tn.data.title}` : tn.data.title}
                        </option>
                      );
                    })}
                  </select>
                  <Button
                    variant="secondary"
                    size="sm"
                    disabled={busy || !canEditActiveCanvas || !selectedSubtitleNodeId}
                    onClick={() => void handleBurnSubtitlesOnly()}
                    icon={<Captions className="h-3.5 w-3.5" />}
                    className="w-full"
                  >
                    一键烧录字幕成片
                  </Button>
                </div>
              </div>
            )}

            {activeTool === 'retake' && (
              <div className="space-y-3.5">
                <div className="text-[14px] font-semibold text-fg">视频重拍与前后延长</div>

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
                    placeholder="可选：补充延长部分的动作描述..."
                  />
                  <div className="grid grid-cols-2 gap-2">
                    <Button
                      variant="secondary"
                      size="sm"
                      disabled={busy || !canEditActiveCanvas}
                      onClick={() => handleExtendShot('prepend')}
                    >
                      ← 片头延长
                    </Button>
                    <Button
                      variant="secondary"
                      size="sm"
                      disabled={busy || !canEditActiveCanvas}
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
                  {activeTool === 'replace' ? '视频主体/元素替换' : '视频杂物/主体移除'}
                </div>

                <Textarea
                  rows={3}
                  value={targetDesc}
                  onChange={(e) => setTargetDesc(e.target.value)}
                  placeholder={
                    activeTool === 'replace'
                      ? '例如：把桌上的水杯替换成参考图中的琥珀香水瓶，保持手部动作和光影一致...'
                      : '例如：移除背景中路过的行人，自然补全街道光影...'
                  }
                  className="resize-none"
                />

                {activeTool === 'replace' && (
                  <div className="space-y-1">
                    <span className="block text-[12px] text-fg-muted">
                      选择画布参考图片（可选）
                    </span>
                    <select
                      value={refImageNodeId}
                      onChange={(e) => setRefImageNodeId(e.target.value)}
                      className="h-8 w-full rounded-[8px] border border-line bg-control px-2.5 text-[12px] text-fg outline-none focus:border-accent"
                    >
                      <option value="">不指定额外图片节点</option>
                      {imageNodes.map((im) => (
                        <option key={im.id} value={im.id}>
                          {im.data.title}
                        </option>
                      ))}
                    </select>
                  </div>
                )}
              </div>
            )}

            {/* Sticky Primary CTA Footer */}
            <div className="sticky bottom-0 mt-3 space-y-2 border-t border-line bg-panel pt-2.5 pb-4">
              {busy && busyMessage && (
                <div className="flex items-center gap-2 rounded-[8px] border border-line bg-control px-3 py-2 text-[12px] font-medium text-fg">
                  <Loader2 className="h-3.5 w-3.5 shrink-0 animate-spin text-accent" />
                  <span>{busyMessage}</span>
                </div>
              )}

              {activeTool === 'trim' && (
                <Button
                  variant="primary"
                  loading={busy}
                  disabled={!canEditActiveCanvas}
                  onClick={() => void handleExportTrimmed()}
                  icon={<Scissors className="h-3.5 w-3.5" />}
                  className="w-full"
                >
                  {selectedSubtitleNodeId ? '导出修剪片段（含字幕压制）' : '导出修剪片段'}
                </Button>
              )}

              {activeTool === 'retake' && (
                <Button
                  variant="primary"
                  disabled={busy || !canEditActiveCanvas}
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
                  disabled={busy || !canEditActiveCanvas}
                  onClick={handleReplaceOrErase}
                  icon={<Sparkles className="h-3.5 w-3.5" />}
                  className="w-full"
                >
                  {activeTool === 'replace' ? '执行替换并生成新节点' : '执行移除并生成新节点'}
                </Button>
              )}

              <div className="text-[11px] leading-relaxed text-fg-faint">
                {!canEditActiveCanvas
                  ? '当前为只读浏览模式，申请编辑权限后可导出剪辑或生成新节点。'
                  : '原视频节点保持不变，剪辑与编辑结果会自动作为关联节点添加到画布。'}
              </div>
            </div>
          </div>
        </div>
      </div>
    </div>,
    document.body,
  );
}
