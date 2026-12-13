import { useEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import {
  AudioLines,
  Captions,
  Music,
  Pause,
  Play,
  Scissors,
  Volume2,
  X,
} from 'lucide-react';
import {
  Badge,
  Button,
  IconButton,
  SegmentedControl,
  type SegmentedOption,
  Slider,
  Switch,
  Textarea,
} from '@/components/ui';
import { useEscapeLayer } from '@/hooks/useEscapeLayer';
import { usePresence } from '@/hooks/usePresence';
import {
  clipAudioNodeApi,
  fetchCanvasDetail,
  type NodeAudioClipResponse,
} from '@/lib/api';
import { LAYERS } from '@/lib/layers';
import { useAudioPlaybackStore } from '@/store/useAudioPlaybackStore';
import { runWithoutTemporalHistory, useCanvasStore } from '@/store/useCanvasStore';
import { type AudioStudioTool, useRuntimeStore } from '@/store/useRuntimeStore';
import type { LumenMediaNode, LumenNode } from '@/types/canvas';

const EMPTY_NODES: LumenNode[] = [];

const AUDIO_TOOL_OPTIONS: SegmentedOption<AudioStudioTool>[] = [
  { value: 'trim', label: '裁剪与淡入淡出', icon: <Scissors className="h-3.5 w-3.5" /> },
  { value: 'subtitles', label: '提取 SRT 字幕节点', icon: <Captions className="h-3.5 w-3.5" /> },
];

const WAVEFORM_BARS = [
  24, 46, 38, 68, 52, 86, 60, 92, 48, 74, 96, 56, 82, 44, 90, 62, 78, 42, 66, 50, 72, 36, 58, 30,
  64, 48, 80, 54,
] as const;

export function AudioStudioModal() {
  const nodeId = useRuntimeStore((s) => s.audioStudioNodeId);
  const activeTool = useRuntimeStore((s) => s.audioStudioTool);
  const openAudioStudio = useRuntimeStore((s) => s.openAudioStudio);
  const setNodeRuntime = useRuntimeStore((s) => s.setNodeRuntime);
  const setComposerBanner = useRuntimeStore((s) => s.setComposerBanner);
  const showToast = useRuntimeStore((s) => s.showToast);
  const pulseFlashingNodes = useRuntimeStore((s) => s.pulseFlashingNodes);
  const pulseHighlightNode = useRuntimeStore((s) => s.pulseHighlightNode);
  const requestViewportFocus = useRuntimeStore((s) => s.requestViewportFocus);

  const activeCanvasId = useCanvasStore((s) => s.activeCanvasId);
  const canEditActiveCanvas = useCanvasStore((s) => s.canEditActiveCanvas);
  const nodes = useCanvasStore((s) => (nodeId ? s.nodes : EMPTY_NODES));
  const upsertServerNodesAndEdges = useCanvasStore((s) => s.upsertServerNodesAndEdges);

  const audioRef = useRef<HTMLAudioElement | null>(null);
  const backdropPointerDownRef = useRef(false);
  const metadataLoadedNodeRef = useRef<string | null>(null);
  const previewStopAtRef = useRef<number | null>(null);
  const isScrubbingRef = useRef(false);

  const [busy, setBusy] = useState(false);

  // Tab 1: Trim & Fade & Gain & Loudness state
  const [audioDuration, setAudioDuration] = useState(15);
  const [playheadSec, setPlayheadSec] = useState(0);
  const [startSec, setStartSec] = useState(0);
  const [endSec, setEndSec] = useState(15);
  const [previewingSegment, setPreviewingSegment] = useState(false);
  const [fadeInSec, setFadeInSec] = useState(0);
  const [fadeOutSec, setFadeOutSec] = useState(0);
  const [volumeGainDb, setVolumeGainDb] = useState(0);
  const [normalizeLoudness, setNormalizeLoudness] = useState(false);
  const [outputFormat, setOutputFormat] = useState<'wav' | 'mp3'>('wav');

  // Tab 2: Extract SRT Subtitles state
  const [textHint, setTextHint] = useState('');

  const node = nodes.find(
    (n): n is LumenMediaNode =>
      n.id === nodeId && n.type === 'mediaNode' && n.data.modality === 'audio',
  );
  const audioUrl = node?.data.output?.url || '';
  const open = Boolean(node && audioUrl);
  const presence = usePresence(open, 200);

  const lastNodeRef = useRef<LumenMediaNode | null>(null);
  const lastUrlRef = useRef('');
  if (node && audioUrl) {
    lastNodeRef.current = node;
    lastUrlRef.current = audioUrl;
  }

  useEscapeLayer(
    open,
    () => {
      if (!busy) openAudioStudio(null);
      return true;
    },
    LAYERS.STUDIO,
  );

  // Register soft-lock editing presence while open
  useEffect(() => {
    if (!open || !nodeId || !canEditActiveCanvas) return;
    useRuntimeStore.getState().setLocalEditingNodeId(nodeId);
    return () => {
      if (useRuntimeStore.getState().localEditingNodeId === nodeId) {
        useRuntimeStore.getState().setLocalEditingNodeId(null);
      }
    };
  }, [open, nodeId, canEditActiveCanvas]);

  // Reset form state when opening a new audio node
  useEffect(() => {
    if (!open || !nodeId) {
      backdropPointerDownRef.current = false;
      previewStopAtRef.current = null;
      setPreviewingSegment(false);
      return;
    }
    useAudioPlaybackStore.getState().stop();
    backdropPointerDownRef.current = false;
    metadataLoadedNodeRef.current = null;
    previewStopAtRef.current = null;
    const curNode = useCanvasStore
      .getState()
      .nodes.find(
        (n): n is LumenMediaNode =>
          n.id === nodeId && n.type === 'mediaNode' && n.data.modality === 'audio',
      );
    const fallbackDur = Math.max(
      1,
      Number(curNode?.data.output?.duration ?? curNode?.data.params?.duration ?? 12),
    );
    const roundedDur = Math.max(0.5, Math.round(fallbackDur * 10) / 10);
    setBusy(false);
    setAudioDuration(roundedDur);
    setPlayheadSec(0);
    setStartSec(0);
    setEndSec(roundedDur);
    setPreviewingSegment(false);
    setFadeInSec(0);
    setFadeOutSec(0);
    setVolumeGainDb(0);
    setNormalizeLoudness(false);
    setOutputFormat(curNode?.data.params?.format === 'mp3' ? 'mp3' : 'wav');
    setTextHint(String(curNode?.data.output?.text || curNode?.data.prompt || ''));
  }, [open, nodeId]);

  const activeNode = node ?? lastNodeRef.current;
  const activeAudioUrl = audioUrl || lastUrlRef.current;

  if (!presence.mounted || !activeNode || !activeAudioUrl || typeof document === 'undefined') {
    return null;
  }

  const guardWritable = (): boolean => {
    if (!useCanvasStore.getState().canEditActiveCanvas) {
      showToast('当前画布为只读浏览模式，无法修改或生成节点', 'warning');
      return false;
    }
    return true;
  };

  const handleWaveformClickSeek = (clientX: number, containerEl: HTMLElement) => {
    const el = audioRef.current;
    if (!el || audioDuration <= 0) return;
    const rect = containerEl.getBoundingClientRect();
    if (rect.width <= 0) return;
    const ratio = Math.max(0, Math.min(1, (clientX - rect.left) / rect.width));
    const targetSec = Number((ratio * audioDuration).toFixed(2));
    setPlayheadSec(targetSec);
    try {
      el.currentTime = targetSec;
    } catch {
      // ignore unbuffered seek error
    }
  };

  const handlePreviewSegment = () => {
    const el = audioRef.current;
    if (!el) return;
    if (previewingSegment) {
      previewStopAtRef.current = null;
      el.pause();
      setPreviewingSegment(false);
      return;
    }
    const safeStart = Math.max(0, Math.min(startSec, Math.max(0, audioDuration - 0.1)));
    const safeEnd = Math.max(safeStart + 0.2, Math.min(endSec, audioDuration));
    previewStopAtRef.current = safeEnd;
    setPreviewingSegment(true);
    try {
      el.currentTime = safeStart;
      setPlayheadSec(safeStart);
    } catch {
      // ignore unbuffered seek error
    }
    void el.play().catch(() => {
      previewStopAtRef.current = null;
      setPreviewingSegment(false);
    });
  };

  const finalizeAudioClipSuccess = async (
    res: NodeAudioClipResponse,
    toastText: string,
  ) => {
    if (activeCanvasId) {
      try {
        const detail = await fetchCanvasDetail(activeCanvasId);
        upsertServerNodesAndEdges(
          (detail.nodes ?? []) as unknown as Record<string, unknown>[],
          (detail.edges ?? []) as unknown as Record<string, unknown>[],
        );
      } catch {
        // SSE stream also syncs server nodes if available
      }
    }

    const createdId = res.node_id;
    if (createdId) {
      setNodeRuntime(createdId, {
        status: 'done',
        progress: 100,
        lockedByAgent: false,
        message: '',
      });
    }

    openAudioStudio(null);

    if (createdId) {
      runWithoutTemporalHistory(() => {
        useCanvasStore.setState((s) => ({
          nodes: s.nodes.map((n) => ({ ...n, selected: n.id === createdId })),
        }));
      });
      pulseFlashingNodes([createdId]);
      pulseHighlightNode(createdId);
      requestViewportFocus({ nodeIds: [createdId], highlight: true, ts: Date.now() });
    }

    showToast(toastText, 'success');
    setComposerBanner({ kind: 'delivered', agentText: toastText });
  };

  const handleExportProcessedAudio = async () => {
    if (!guardWritable() || busy) return;
    const safeStart = Math.max(0, Math.min(startSec, Math.max(0, audioDuration - 0.2)));
    const safeEnd = Math.max(safeStart + 0.2, Math.min(endSec, audioDuration));
    setBusy(true);
    try {
      const res = await clipAudioNodeApi(activeNode.id, {
        mode: 'process',
        start_sec: Number(safeStart.toFixed(2)),
        end_sec: Number(safeEnd.toFixed(2)),
        fade_in_sec: fadeInSec,
        fade_out_sec: fadeOutSec,
        volume_gain_db: volumeGainDb,
        normalize_loudness: normalizeLoudness,
        output_format: outputFormat,
        save_to_canvas: true,
      });
      await finalizeAudioClipSuccess(res, '零模型消耗 · 已导出精修音频节点');
    } catch (err) {
      const msg = err instanceof Error ? err.message : '导出精修音频失败';
      showToast(msg, 'warning');
      setComposerBanner({ kind: 'error', text: msg });
    } finally {
      setBusy(false);
    }
  };

  const handleExtractSubtitles = async () => {
    if (!guardWritable() || busy) return;
    setBusy(true);
    try {
      const res = await clipAudioNodeApi(activeNode.id, {
        mode: 'extract_subtitles',
        dialogue_hint: textHint.trim() || null,
        save_to_canvas: true,
      });
      await finalizeAudioClipSuccess(res, '已在右侧生成时间轴对齐的 SRT 字幕节点');
    } catch (err) {
      const msg = err instanceof Error ? err.message : '提取 SRT 字幕节点失败';
      showToast(msg, 'warning');
      setComposerBanner({ kind: 'error', text: msg });
    } finally {
      setBusy(false);
    }
  };

  const syncAudioDurationElement = (el: HTMLAudioElement) => {
    const rawDur = el.duration;
    if (Number.isFinite(rawDur) && rawDur > 0) {
      const accurateDur = Math.max(0.5, Math.round(rawDur * 10) / 10);
      setAudioDuration(accurateDur);
      setPlayheadSec((prev) => Math.max(0, Math.min(prev, accurateDur)));
      if (metadataLoadedNodeRef.current !== activeNode.id) {
        metadataLoadedNodeRef.current = activeNode.id;
        setStartSec(0);
        setEndSec(accurateDur);
      } else {
        setStartSec((prev) =>
          Math.max(0, Math.min(prev, Math.max(0, accurateDur - 0.2))),
        );
        setEndSec((prev) => Math.max(0.2, Math.min(prev, accurateDur)));
      }
    }
  };

  const selectedSegmentDur = Math.max(0.1, endSec - startSec);
  const playheadRatio = audioDuration > 0 ? Math.min(1, Math.max(0, playheadSec / audioDuration)) : 0;

  return createPortal(
    <div
      role="dialog"
      aria-modal="true"
      aria-label="音频无损剪辑与字幕提取工坊"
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
        if (shouldClose) openAudioStudio(null);
      }}
      className={`fixed inset-0 flex items-center justify-center p-4 sm:p-6 transition-opacity duration-180 ease-[cubic-bezier(0.2,0.8,0.2,1)] ${
        presence.active
          ? 'bg-scrim opacity-100 backdrop-blur-[6px]'
          : 'pointer-events-none opacity-0'
      }`}
    >
      <div
        onClick={(e) => e.stopPropagation()}
        className={`flex max-h-[calc(100dvh-32px)] sm:max-h-[calc(100dvh-48px)] w-full max-w-[940px] flex-col overflow-hidden rounded-[22px] border border-line-strong/80 bg-shell/96 text-fg shadow-lm-lg backdrop-blur-2xl transition-[opacity,transform] duration-200 ease-[cubic-bezier(0.2,0.8,0.2,1)] ${
          presence.active ? 'scale-100 opacity-100' : 'scale-[0.98] opacity-0'
        }`}
      >
        {/* Top Header Bar */}
        <header className="flex min-h-[56px] shrink-0 items-center justify-between gap-3 border-b border-line px-5 py-2.5 sm:px-6">
          {/* Left: Modality Icon + Source Node Title + Duration Spec */}
          <div className="flex min-w-0 items-center gap-2">
            <Music className="h-3.5 w-3.5 shrink-0 text-fg-muted" strokeWidth={1.75} />
            <span className="max-w-[180px] truncate text-[13px] font-semibold text-fg">
              {activeNode.data.title || '音频节点'}
            </span>
            <Badge className="tabular-nums">{audioDuration.toFixed(1)}s</Badge>
          </div>

          {/* Center: SegmentedControl switching studio tools */}
          <div className="min-w-0 overflow-x-auto">
            <SegmentedControl
              size="sm"
              options={AUDIO_TOOL_OPTIONS}
              value={activeTool}
              onChange={(nextTool) => {
                if (!busy) openAudioStudio(activeNode.id, nextTool);
              }}
            />
          </div>

          {/* Right: Close IconButton */}
          <IconButton
            disabled={busy}
            onClick={() => {
              if (!busy) openAudioStudio(null);
            }}
            aria-label="关闭音频工坊"
            className="-mr-1.5"
          >
            <X className="h-4 w-4" />
          </IconButton>
        </header>

        {/* Body */}
        <div className="grid min-h-0 flex-1 grid-cols-1 gap-5 overflow-y-auto p-5 sm:p-6 md:grid-cols-[1fr_348px] md:overflow-hidden">
          {/* Left Stage: Dark Studio Waveform & Audio Player */}
          <div className="flex min-h-0 flex-col items-center justify-between rounded-[12px] border border-line bg-[#0b0c0f] p-6 text-white [color-scheme:dark]">
            <div className="flex w-full items-center justify-between gap-3">
              <div className="flex min-w-0 items-center gap-3">
                <span className="flex h-9 w-9 shrink-0 items-center justify-center rounded-[8px] border border-white/12 bg-white/[0.06] text-[var(--lm-mod-audio)]">
                  <AudioLines className="h-4 w-4" />
                </span>
                <div className="min-w-0">
                  <div className="truncate text-[13px] font-semibold text-white">
                    {activeNode.data.title || '音频片段'}
                  </div>
                  <div className="mt-0.5 truncate text-[11px] text-white/55 tabular-nums">
                    总时长 {audioDuration.toFixed(1)}s · 已选 {selectedSegmentDur.toFixed(1)}s
                  </div>
                </div>
              </div>

              <span className="rounded-[6px] border border-white/12 bg-white/[0.06] px-2 py-0.5 font-mono text-[11px] text-white/80 tabular-nums">
                {playheadSec.toFixed(1)}s
              </span>
            </div>

            {/* Interactive Scrubbable Waveform Bars (--lm-mod-audio in trim range vs subtle white outside) */}
            <div
              role="slider"
              tabIndex={0}
              aria-label="拖拽或点击波形定位音频播放位置"
              aria-valuemin={0}
              aria-valuemax={audioDuration}
              aria-valuenow={playheadSec}
              title="拖拽或点击波形任意位置跳转试听（支持 ← / → 键微调）"
              onPointerDown={(e) => {
                if (e.button !== 0 && e.pointerType === 'mouse') return;
                e.stopPropagation();
                isScrubbingRef.current = true;
                try {
                  e.currentTarget.setPointerCapture(e.pointerId);
                } catch {
                  // ignore pointer capture error
                }
                e.currentTarget.focus({ preventScroll: true });
                handleWaveformClickSeek(e.clientX, e.currentTarget);
              }}
              onPointerMove={(e) => {
                if (!isScrubbingRef.current) return;
                handleWaveformClickSeek(e.clientX, e.currentTarget);
              }}
              onPointerUp={(e) => {
                if (!isScrubbingRef.current) return;
                isScrubbingRef.current = false;
                try {
                  e.currentTarget.releasePointerCapture(e.pointerId);
                } catch {
                  // ignore
                }
              }}
              onPointerCancel={() => {
                isScrubbingRef.current = false;
              }}
              onKeyDown={(e) => {
                const el = audioRef.current;
                if (!el || audioDuration <= 0) return;
                if (e.key === 'ArrowRight' || e.key === 'ArrowLeft') {
                  e.preventDefault();
                  e.stopPropagation();
                  const delta = e.key === 'ArrowRight' ? 1 : -1;
                  const next = Math.max(0, Math.min(audioDuration, (el.currentTime || 0) + delta));
                  setPlayheadSec(next);
                  try {
                    el.currentTime = next;
                  } catch {
                    // ignore
                  }
                } else if (e.key === 'Home' || e.key === 'End') {
                  e.preventDefault();
                  e.stopPropagation();
                  const next = e.key === 'Home' ? startSec : endSec;
                  setPlayheadSec(next);
                  try {
                    el.currentTime = next;
                  } catch {
                    // ignore
                  }
                }
              }}
              className="relative my-5 flex h-28 w-full touch-none items-center justify-between gap-1.5 rounded-[8px] px-2 py-2 outline-none focus-visible:ring-2 focus-visible:ring-accent/60 cursor-pointer select-none"
            >
              {WAVEFORM_BARS.map((hPct, idx, arr) => {
                const barRatio = idx / Math.max(1, arr.length - 1);
                const inRatio = audioDuration > 0 ? startSec / audioDuration : 0;
                const outRatio = audioDuration > 0 ? endSec / audioDuration : 1;
                const inRange = barRatio >= inRatio - 0.02 && barRatio <= outRatio + 0.02;
                const passedPlayhead = barRatio <= playheadRatio + 0.01;
                return (
                  <span
                    key={idx}
                    style={{
                      height: `${hPct}%`,
                      backgroundColor: inRange
                        ? 'var(--lm-mod-audio)'
                        : 'rgba(255, 255, 255, 0.18)',
                    }}
                    className={`flex-1 rounded-[3px] transition-opacity duration-120 ${
                      inRange ? (passedPlayhead ? 'opacity-100' : 'opacity-78') : 'opacity-100'
                    }`}
                  />
                );
              })}
            </div>

            <div className="w-full space-y-2.5">
              <audio
                ref={audioRef}
                src={activeAudioUrl}
                controls
                onPlay={() => useAudioPlaybackStore.getState().stop()}
                onLoadedMetadata={(e) => syncAudioDurationElement(e.currentTarget)}
                onDurationChange={(e) => syncAudioDurationElement(e.currentTarget)}
                onSeeked={(e) => {
                  if (!isScrubbingRef.current) {
                    setPlayheadSec(Math.min(audioDuration, Math.max(0, e.currentTarget.currentTime || 0)));
                  }
                }}
                onTimeUpdate={(e) => {
                  const cur = e.currentTarget.currentTime || 0;
                  if (!isScrubbingRef.current) {
                    setPlayheadSec(Math.min(audioDuration, Math.max(0, cur)));
                  }
                  const stopAt = previewStopAtRef.current;
                  if (stopAt !== null && cur >= stopAt) {
                    e.currentTarget.pause();
                    setPlayheadSec(startSec);
                    try {
                      e.currentTarget.currentTime = startSec;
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
                  if (previewStopAtRef.current !== null && audioRef.current?.paused) {
                    previewStopAtRef.current = null;
                    setPreviewingSegment(false);
                  }
                }}
                className="w-full"
              />

              <div className="flex items-center justify-between text-[11px] text-white/65">
                <span className="tabular-nums">
                  选段：{startSec.toFixed(1)}s – {endSec.toFixed(1)}s
                </span>
                <button
                  type="button"
                  disabled={busy}
                  onClick={handlePreviewSegment}
                  className="inline-flex h-7 items-center gap-1.5 rounded-[8px] border border-white/15 bg-white/[0.08] px-2.5 text-[12px] font-medium text-white transition-colors hover:bg-white/[0.14] disabled:opacity-45 cursor-pointer"
                >
                  {previewingSegment ? (
                    <>
                      <Pause className="h-3 w-3 fill-current" />
                      <span>停止试听</span>
                    </>
                  ) : (
                    <>
                      <Play className="h-3 w-3 fill-current" />
                      <span>试听选段</span>
                    </>
                  )}
                </button>
              </div>
            </div>
          </div>

          {/* Right Inspector Panel */}
          <div className="flex min-h-0 flex-col justify-between rounded-[12px] border border-line bg-panel px-5 pt-5 pb-0 md:overflow-y-auto">
            {activeTool === 'trim' ? (
              <div className="space-y-3.5">
                <div className="flex items-center justify-between gap-2">
                  <span className="text-[14px] font-semibold text-fg">
                    FFmpeg 音频裁剪与精修
                  </span>
                  <Badge tone="ok">零模型消耗</Badge>
                </div>

                {/* In / Out Sliders (Unified 0..audioDuration scale) */}
                <div className="space-y-2.5 rounded-[12px] border border-line bg-elevated p-3">
                  <div className="space-y-1">
                    <div className="flex justify-between text-[11px] text-fg-muted">
                      <span>入点 (start_sec)</span>
                      <span className="font-mono font-medium text-fg tabular-nums">
                        {startSec.toFixed(1)}s
                      </span>
                    </div>
                    <Slider
                      min={0}
                      max={Math.max(0.5, audioDuration)}
                      step={0.1}
                      disabled={busy}
                      value={Math.min(startSec, Math.max(0, endSec - 0.2))}
                      onChange={(v) =>
                        setStartSec(
                          Number(Math.max(0, Math.min(v, Math.max(0, endSec - 0.2))).toFixed(1)),
                        )
                      }
                      ariaLabel="入点起点"
                    />
                  </div>

                  <div className="space-y-1">
                    <div className="flex justify-between text-[11px] text-fg-muted">
                      <span>出点 (end_sec)</span>
                      <span className="font-mono font-medium text-fg tabular-nums">
                        {endSec.toFixed(1)}s
                      </span>
                    </div>
                    <Slider
                      min={0}
                      max={Math.max(0.5, audioDuration)}
                      step={0.1}
                      disabled={busy}
                      value={Math.max(startSec + 0.2, Math.min(endSec, audioDuration))}
                      onChange={(v) =>
                        setEndSec(
                          Number(Math.min(audioDuration, Math.max(startSec + 0.2, v)).toFixed(1)),
                        )
                      }
                      ariaLabel="出点终点"
                    />
                  </div>
                </div>

                {/* Fade In / Fade Out & Gain & Loudness Normalization */}
                <div className="space-y-2.5 rounded-[12px] border border-line bg-elevated p-3">
                  <div className="grid grid-cols-2 gap-3">
                    <div className="space-y-1">
                      <div className="flex justify-between text-[11px] text-fg-muted">
                        <span>首部淡入</span>
                        <span className="font-mono text-fg tabular-nums">
                          {fadeInSec.toFixed(1)}s
                        </span>
                      </div>
                      <Slider
                        min={0}
                        max={5}
                        step={0.5}
                        disabled={busy}
                        value={fadeInSec}
                        onChange={setFadeInSec}
                        ariaLabel="首部淡入时长"
                      />
                    </div>

                    <div className="space-y-1">
                      <div className="flex justify-between text-[11px] text-fg-muted">
                        <span>尾部淡出</span>
                        <span className="font-mono text-fg tabular-nums">
                          {fadeOutSec.toFixed(1)}s
                        </span>
                      </div>
                      <Slider
                        min={0}
                        max={5}
                        step={0.5}
                        disabled={busy}
                        value={fadeOutSec}
                        onChange={setFadeOutSec}
                        ariaLabel="尾部淡出时长"
                      />
                    </div>
                  </div>

                  <div className="space-y-1">
                    <div className="flex items-center justify-between text-[11px] text-fg-muted">
                      <span className="inline-flex items-center gap-1">
                        <Volume2 className="h-3 w-3" />
                        <span>音量增益</span>
                      </span>
                      <span className="font-mono text-fg tabular-nums">
                        {volumeGainDb > 0 ? `+${volumeGainDb}` : volumeGainDb} dB
                      </span>
                    </div>
                    <Slider
                      min={-12}
                      max={12}
                      step={0.5}
                      disabled={busy}
                      value={volumeGainDb}
                      onChange={setVolumeGainDb}
                      ariaLabel="音量增益"
                    />
                  </div>

                  <div className="flex items-center justify-between gap-2 border-t border-line pt-2.5">
                    <span className="text-[12px] font-medium text-fg">
                      智能响度均衡 (EBU R128)
                    </span>
                    <Switch
                      size="sm"
                      disabled={busy}
                      checked={normalizeLoudness}
                      onChange={setNormalizeLoudness}
                      ariaLabel="智能响度均衡"
                    />
                  </div>
                </div>

                {/* Output Format SegmentedControl */}
                <div className="flex items-center justify-between gap-2">
                  <span className="text-[12px] font-medium text-fg-muted">导出封装格式</span>
                  <SegmentedControl
                    size="sm"
                    value={outputFormat}
                    onChange={(fmt) => {
                      if (!busy) setOutputFormat(fmt);
                    }}
                    options={[
                      { value: 'wav', label: 'WAV' },
                      { value: 'mp3', label: 'MP3' },
                    ]}
                  />
                </div>
              </div>
            ) : (
              <div className="space-y-3.5">
                <div>
                  <div className="text-[14px] font-semibold text-fg">
                    提取时间轴对齐 SRT 字幕节点
                  </div>
                  <p className="mt-1 text-[12px] leading-relaxed text-fg-muted">
                    粘贴或核对旁白台词文本，系统将按音频真实总时长精准切分对齐 SRT 时间码；若已配置语音识别也可留空自动转写。
                  </p>
                </div>

                <Textarea
                  rows={7}
                  disabled={busy}
                  value={textHint}
                  onChange={(e) => setTextHint(e.target.value)}
                  placeholder="粘贴或编辑配音台词脚本（按句/换行自动对齐音频总时长生成标准 SRT 字幕；若已配置语音转写服务也可留空直接识别）..."
                  className="resize-none"
                />
              </div>
            )}

            {/* Sticky Primary CTA Footer */}
            <div className="sticky bottom-0 mt-4 space-y-2 border-t border-line bg-panel pt-3 pb-5">
              {activeTool === 'trim' ? (
                <Button
                  variant="primary"
                  loading={busy}
                  disabled={!canEditActiveCanvas}
                  onClick={() => void handleExportProcessedAudio()}
                  icon={<Scissors className="h-3.5 w-3.5" />}
                  className="w-full"
                >
                  零消耗导出精修音频节点
                </Button>
              ) : (
                <Button
                  variant="primary"
                  loading={busy}
                  disabled={!canEditActiveCanvas}
                  onClick={() => void handleExtractSubtitles()}
                  icon={<Captions className="h-3.5 w-3.5" />}
                  className="w-full"
                >
                  生成相连 SRT 字幕节点
                </Button>
              )}

              <div className="text-[11px] leading-relaxed text-fg-faint">
                非破坏性工作流：原音频节点完整保留，导出音频或 SRT 字幕自动排布在右侧相连节点中。
              </div>
            </div>
          </div>
        </div>
      </div>
    </div>,
    document.body,
  );
}
