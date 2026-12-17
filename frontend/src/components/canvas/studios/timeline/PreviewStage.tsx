import { type RefObject, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import {
  AlertTriangle,
  Captions,
  Loader2,
  Pause,
  Play,
  Repeat,
  SkipBack,
  SkipForward,
  Sparkles,
  X,
} from 'lucide-react';
import {
  cancelTimelineRenderJobApi,
  fetchTimelineRenderJobApi,
  isTerminalTimelineJobStatus,
  startTimelineRenderApi,
  type TimelineRenderJob,
} from '@/api/timeline';
import { Button, Chip, IconButton } from '@/components/ui';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import { activeCueAt, formatTimecode, normalizeSpecClient, validateSpecForRender } from './timelineMath';
import { useTimelineStudio } from './TimelineStudioContext';
import type { TimelineSubtitlePreset } from './types';

function parseRatio(raw: string): number {
  const m = raw.match(/^(\d+(?:\.\d+)?)\s*[:/x]\s*(\d+(?:\.\d+)?)$/);
  if (!m) return 16 / 9;
  const w = Number(m[1]);
  const h = Number(m[2]);
  return w > 0 && h > 0 ? w / h : 16 / 9;
}

const PRESET_WRAP_CLS: Record<TimelineSubtitlePreset, string> = {
  cinema_clean: 'inset-x-[6%] bottom-[7%] justify-center',
  classic_box: 'inset-x-[6%] bottom-[6%] justify-center',
  bold_short: 'inset-x-[5%] bottom-[18%] justify-center',
  bold_short_white: 'inset-x-[5%] bottom-[18%] justify-center',
  top_caption: 'inset-x-[6%] top-[6%] justify-center',
};

function presetTextStyle(preset: TimelineSubtitlePreset, stageH: number): React.CSSProperties {
  const base = Math.max(11, stageH * 0.045);
  switch (preset) {
    case 'classic_box':
      return {
        fontSize: base,
        background: 'rgba(0,0,0,0.62)',
        padding: '0.2em 0.6em',
        borderRadius: 4,
        color: '#fff',
        fontWeight: 500,
      };
    case 'bold_short':
      return {
        fontSize: base * 1.35,
        color: '#FFE45C',
        fontWeight: 800,
        WebkitTextStroke: `${Math.max(1, base * 0.08)}px #000`,
        textShadow: '0 2px 0 rgba(0,0,0,0.6)',
        letterSpacing: '0.02em',
      };
    case 'bold_short_white':
      return {
        fontSize: base * 1.35,
        color: '#FFFFFF',
        fontWeight: 800,
        WebkitTextStroke: `${Math.max(1.2, base * 0.09)}px #000000`,
        paintOrder: 'stroke fill',
        textShadow: '0 2px 4px rgba(0,0,0,0.85), 0 0 2px #000000',
        letterSpacing: '0.02em',
      };
    case 'top_caption':
      return {
        fontSize: base * 0.9,
        color: '#fff',
        fontWeight: 500,
        textShadow: '0 1px 3px rgba(0,0,0,0.85)',
      };
    default:
      return {
        fontSize: base,
        color: '#fff',
        fontWeight: 500,
        textShadow: '0 1px 2px rgba(0,0,0,0.9), 0 0 6px rgba(0,0,0,0.5)',
      };
  }
}

export interface PreviewStageProps {
  videoARef: RefObject<HTMLVideoElement | null>;
  videoBRef: RefObject<HTMLVideoElement | null>;
  imageARef?: RefObject<HTMLImageElement | null>;
  imageBRef?: RefObject<HTMLImageElement | null>;
  flashOverlayRef: RefObject<HTMLDivElement | null>;
  loop: boolean;
  setLoop: (v: boolean) => void;
}

export function PreviewStage({
  videoARef,
  videoBRef,
  imageARef,
  imageBRef,
  flashOverlayRef,
  loop,
  setLoop,
}: PreviewStageProps) {
  const studio = useTimelineStudio();
  const { state, playback, previewRatio, canvasId, isAuthenticated } = studio;
  const { spec, layout } = state;
  const wrapRef = useRef<HTMLDivElement | null>(null);
  const timecodeRef = useRef<HTMLSpanElement | null>(null);
  const [stageSize, setStageSize] = useState({ w: 0, h: 0 });
  const [showSubs, setShowSubs] = useState(true);
  const [cueText, setCueText] = useState('');
  const [proxyJobId, setProxyJobId] = useState<string | null>(null);
  const [proxyStarting, setProxyStarting] = useState(false);
  const [proxyOpen, setProxyOpen] = useState(false);
  const proxyJob = useRuntimeStore((s) => (proxyJobId ? s.timelineRenderJobs[proxyJobId] : undefined));
  const upsertJob = useRuntimeStore((s) => s.upsertTimelineRenderJob);
  const showToast = useRuntimeStore((s) => s.showToast);

  const ratio = useMemo(() => parseRatio(previewRatio), [previewRatio]);

  useLayoutEffect(() => {
    const el = wrapRef.current;
    if (!el) return;
    const measure = () => {
      const rect = el.getBoundingClientRect();
      const availW = Math.max(0, rect.width);
      const availH = Math.max(0, rect.height);
      let w = availW;
      let h = w / ratio;
      if (h > availH) {
        h = availH;
        w = h * ratio;
      }
      setStageSize((prev) =>
        Math.abs(prev.w - w) < 1 && Math.abs(prev.h - h) < 1 ? prev : { w: Math.floor(w), h: Math.floor(h) },
      );
    };
    measure();
    const ro = new ResizeObserver(measure);
    ro.observe(el);
    return () => ro.disconnect();
  }, [ratio]);

  // Timecode + subtitle overlay driven by the playback clock (no React re-render per frame)
  const cues = spec.subtitle?.cues;
  const cuesRef = useRef(cues);
  cuesRef.current = cues;
  useEffect(() => {
    let lastText = '';
    return playback.subscribe((t) => {
      if (timecodeRef.current) timecodeRef.current.textContent = formatTimecode(t);
      const cue = cuesRef.current ? activeCueAt(cuesRef.current, t) : null;
      const text = cue?.text ?? '';
      if (text !== lastText) {
        lastText = text;
        setCueText(text);
      }
    });
  }, [playback]);
  // Re-evaluate cue when cues change while paused
  useEffect(() => {
    const cue = cues ? activeCueAt(cues, playback.getTime()) : null;
    setCueText(cue?.text ?? '');
  }, [cues, playback]);

  // 2.5s polling fallback while proxyJobId is non-terminal
  useEffect(() => {
    if (!canvasId || !proxyJobId) return;
    if (proxyJob && isTerminalTimelineJobStatus(proxyJob.status)) return;
    const timer = window.setInterval(() => {
      void fetchTimelineRenderJobApi(canvasId, proxyJobId)
        .then((fresh) => upsertJob(fresh))
        .catch(() => {});
    }, 2500);
    return () => window.clearInterval(timer);
  }, [canvasId, proxyJobId, proxyJob, upsertJob]);

  // Auto-close proxy overlay whenever live playback starts or spec edits occur
  useEffect(() => {
    if (playback.isPlaying) {
      setProxyOpen(false);
    }
  }, [playback.isPlaying]);

  const prevSpecRef = useRef(spec);
  useEffect(() => {
    if (prevSpecRef.current !== spec) {
      prevSpecRef.current = spec;
      setProxyOpen(false);
    }
  }, [spec]);

  // Proxy job completion → open proxy player
  useEffect(() => {
    if (!proxyJob) return;
    if (proxyJob.status === 'done' && proxyJob.result?.url) {
      setProxyOpen(true);
      playback.pause();
    } else if (proxyJob.status === 'failed') {
      showToast(proxyJob.error || '精确预览渲染失败', 'warning');
      setProxyJobId(null);
    } else if (proxyJob.status === 'cancelled') {
      setProxyJobId(null);
    }
  }, [proxyJob, playback, showToast]);

  const proxyBusy =
    proxyStarting || Boolean(proxyJob && !isTerminalTimelineJobStatus(proxyJob.status));

  const cancelProxy = async () => {
    if (!canvasId || !proxyJobId) return;
    try {
      await cancelTimelineRenderJobApi(canvasId, proxyJobId);
      upsertJob({
        ...(proxyJob ?? {
          job_id: proxyJobId,
          canvas_id: canvasId,
          kind: 'render',
          quality: 'proxy',
          save_mode: 'export_only',
          progress: 0,
          result: null,
          error: null,
        }),
        status: 'cancelled',
        stage: '已取消',
      });
      setProxyJobId(null);
      setProxyOpen(false);
    } catch (err) {
      showToast(err instanceof Error ? err.message : '取消预览失败', 'warning');
    }
  };

  const startProxy = async () => {
    if (!canvasId || proxyBusy) return;
    const issues = validateSpecForRender(spec, layout);
    if (issues.length > 0) {
      showToast(issues[0], 'warning');
      return;
    }
    setProxyStarting(true);
    try {
      const res = await startTimelineRenderApi(canvasId, {
        timeline_spec: { ...normalizeSpecClient(spec), revision: state.baseRevision },
        save_mode: 'export_only',
        quality: 'proxy',
      });
      const job: TimelineRenderJob = {
        job_id: res.job_id,
        canvas_id: canvasId,
        kind: 'render',
        quality: 'proxy',
        save_mode: 'export_only',
        status: res.status || 'queued',
        progress: 0,
        stage: '排队中',
        result: null,
        error: null,
        client_timeline_node_id: state.nodeId,
      };
      upsertJob(job);
      setProxyJobId(res.job_id);
      setProxyOpen(false);
    } catch (err) {
      showToast(err instanceof Error ? err.message : '精确预览提交失败', 'warning');
    } finally {
      setProxyStarting(false);
    }
  };

  const jumpEdge = (dir: -1 | 1) => {
    const t = playback.getTime();
    const edges = [0, ...layout.clips.map((c) => c.start_sec), layout.total_duration_sec];
    const sorted = Array.from(new Set(edges)).sort((a, b) => a - b);
    const target =
      dir < 0
        ? [...sorted].reverse().find((e) => e < t - 0.05) ?? 0
        : sorted.find((e) => e > t + 0.05) ?? layout.total_duration_sec;
    playback.seek(target);
  };

  const preset = spec.subtitle?.style_preset ?? 'cinema_clean';
  const subsVisible = showSubs && Boolean(spec.subtitle?.enabled) && Boolean(cueText);
  const proxyUrl = proxyOpen && proxyJob?.status === 'done' ? proxyJob.result?.url : '';

  return (
    <div className="flex min-h-0 min-w-0 flex-1 flex-col gap-2">
      <div ref={wrapRef} className="relative flex min-h-0 flex-1 items-center justify-center">
        <div
          style={{ width: stageSize.w, height: stageSize.h }}
          onClick={() => !proxyUrl && playback.toggle()}
          className="relative overflow-hidden rounded-[10px] border border-line bg-black [color-scheme:dark] cursor-pointer"
        >
          <video
            ref={videoARef}
            playsInline
            preload="auto"
            muted
            className="absolute inset-0 h-full w-full object-contain will-change-[opacity,transform]"
          />
          <video
            ref={videoBRef}
            playsInline
            preload="auto"
            muted
            className="absolute inset-0 h-full w-full object-contain will-change-[opacity,transform]"
          />
          <img
            ref={imageARef}
            alt=""
            draggable={false}
            style={{ opacity: 0 }}
            className="pointer-events-none absolute inset-0 h-full w-full object-cover will-change-[opacity,transform]"
          />
          <img
            ref={imageBRef}
            alt=""
            draggable={false}
            style={{ opacity: 0 }}
            className="pointer-events-none absolute inset-0 h-full w-full object-cover will-change-[opacity,transform]"
          />
          <div
            ref={flashOverlayRef}
            className="pointer-events-none absolute inset-0 z-[3] bg-white"
            style={{ opacity: 0 }}
          />
          {spec.video_clips.length === 0 && (
            <div className="absolute inset-0 z-[4] flex flex-col items-center justify-center gap-2 text-white/55">
              <Sparkles className="h-6 w-6" />
              <span className="text-[12px]">从左侧素材栏把视频或图片拖到 V1 轨道开始剪辑</span>
            </div>
          )}
          {subsVisible && (
            <div className={`pointer-events-none absolute z-[5] flex ${PRESET_WRAP_CLS[preset]}`}>
              <div
                style={presetTextStyle(preset, stageSize.h)}
                className="max-w-full text-center leading-snug whitespace-pre-wrap"
              >
                {cueText}
              </div>
            </div>
          )}
          {!playback.isPlaying && spec.video_clips.length > 0 && !proxyUrl && (
            <div className="pointer-events-none absolute inset-0 z-[6] flex items-center justify-center">
              <div className="flex h-11 w-11 items-center justify-center rounded-[12px] border border-white/20 bg-black/65 text-white shadow-lm-lg">
                <Play className="ml-0.5 h-5 w-5 fill-current text-accent" />
              </div>
            </div>
          )}
          {proxyUrl && (
            <div className="absolute inset-0 z-[8] bg-black" onClick={(e) => e.stopPropagation()}>
              <video src={proxyUrl} controls autoPlay playsInline className="h-full w-full object-contain" />
              <div className="absolute top-2 left-2 flex items-center gap-1.5 rounded-[6px] bg-black/70 px-2 py-1 text-[11px] text-white">
                <Sparkles className="h-3 w-3 text-accent" />
                精确预览 · 480P
              </div>
              <button
                type="button"
                onClick={() => setProxyOpen(false)}
                className="absolute top-2 right-2 inline-flex items-center gap-1 rounded-[6px] bg-black/70 px-2 py-1 text-[11px] text-white hover:bg-black cursor-pointer"
                title="返回实时预览"
              >
                <X className="h-3 w-3" />
                返回实时预览
              </button>
            </div>
          )}
        </div>
      </div>

      <div className="flex shrink-0 flex-wrap items-center justify-between gap-2 rounded-[10px] border border-line bg-panel px-2.5 py-1.5">
        <div className="flex items-center gap-1">
          <IconButton size="sm" onClick={() => jumpEdge(-1)} title="上一个剪辑点" aria-label="上一个剪辑点">
            <SkipBack className="h-4 w-4" />
          </IconButton>
          <Button
            variant="primary"
            size="sm"
            onClick={playback.toggle}
            disabled={spec.video_clips.length === 0}
            title="播放 / 暂停 (Space)"
            aria-label={playback.isPlaying ? '暂停' : '播放'}
            className="h-7 w-7 px-0"
          >
            {playback.isPlaying ? (
              <Pause className="h-3.5 w-3.5 fill-current" />
            ) : (
              <Play className="ml-0.5 h-3.5 w-3.5 fill-current" />
            )}
          </Button>
          <IconButton size="sm" onClick={() => jumpEdge(1)} title="下一个剪辑点" aria-label="下一个剪辑点">
            <SkipForward className="h-4 w-4" />
          </IconButton>
          <span className="ml-1.5 font-mono text-[12px] text-fg tabular-nums">
            <span ref={timecodeRef}>00:00.00</span>
            <span className="text-fg-faint"> / {formatTimecode(layout.total_duration_sec)}</span>
          </span>
        </div>
        <div className="flex flex-wrap items-center gap-1.5">
          {playback.clampHint && (
            <span
              className="inline-flex items-center gap-1 rounded-full border border-warn/30 bg-warn/10 px-2 py-0.5 text-[11px] text-warn"
              title="浏览器预览最大只能播放到 0dB，增益部分以渲染成片为准"
            >
              <AlertTriangle className="h-3 w-3" />
              预览已钳制，以渲染为准
            </span>
          )}
          {playback.audioFallback && (
            <span
              className="hidden rounded-full border border-line px-2 py-0.5 text-[11px] text-fg-faint xl:inline"
              title="部分跨域音频无法接入 Web Audio，已降级为普通播放；淡入淡出/闪避为近似效果"
            >
              部分音频为近似预览
            </span>
          )}
          <Chip active={loop} onClick={() => setLoop(!loop)} title="循环播放">
            <Repeat className="h-3 w-3" />
            <span>循环</span>
          </Chip>
          <Chip active={showSubs} onClick={() => setShowSubs((v) => !v)} title="显示 / 隐藏字幕叠层">
            <Captions className="h-3.5 w-3.5" />
            <span>字幕</span>
          </Chip>
          <Button
            size="sm"
            onClick={() => void startProxy()}
            disabled={!isAuthenticated || !canvasId || spec.video_clips.length === 0 || proxyBusy}
            title="服务端快速渲染 480P 代理预览：转场、增益、字幕与成片完全一致"
            icon={proxyBusy ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Sparkles className="h-3.5 w-3.5" />}
          >
            {proxyBusy
              ? `渲染中 ${Math.round(proxyJob?.progress ?? 0)}%`
              : proxyJob?.status === 'done' && !proxyOpen
                ? '重看精确预览'
                : '精确预览(480P)'}
          </Button>
          {proxyBusy && proxyJobId && !proxyStarting && (
            <button
              type="button"
              onClick={() => void cancelProxy()}
              title="取消精确预览渲染"
              className="inline-flex items-center gap-0.5 text-[11px] text-danger hover:underline cursor-pointer"
            >
              <X className="h-3 w-3" />
              取消
            </button>
          )}
          {proxyJob?.status === 'done' && !proxyOpen && proxyJob.result?.url && (
            <button
              type="button"
              className="text-[11px] text-accent hover:underline cursor-pointer"
              onClick={() => setProxyOpen(true)}
            >
              打开
            </button>
          )}
        </div>
      </div>
    </div>
  );
}
