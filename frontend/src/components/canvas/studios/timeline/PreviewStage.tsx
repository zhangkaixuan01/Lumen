import { requestTimelineCancel, timelineOrigin } from './useTimelineJobPolling';
import {
  type ReactNode,
  type RefObject,
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from 'react';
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
  isTerminalTimelineJobStatus,
  startTimelineRenderApi,
  type TimelineRenderJob,
} from '@/api/timeline';
import { Button, Chip, IconButton } from '@/components/ui';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import {
  activeCueAt,
  clamp,
  findClipIndexAt,
  formatTimecode,
  normalizeSpecClient,
  validateSpecForRender,
} from './timelineMath';
import { useTimelineStudio } from './TimelineStudioContext';
import {
  TIMELINE_LIMITS,
  type TimelineSubtitlePreset,
  type TimelineVideoClip,
} from './types';

function computeVideoClipZoomMotionTransform(
  clip: TimelineVideoClip | null | undefined,
  progress: number,
  localTime: number,
): string {
  if (!clip || clip.media_type === 'image') return 'none';
  const baseScale = clamp(
    typeof clip.scale === 'number' && Number.isFinite(clip.scale) ? clip.scale : 1,
    TIMELINE_LIMITS.VIDEO_SCALE[0],
    TIMELINE_LIMITS.VIDEO_SCALE[1],
  );
  const posX = clamp(
    typeof clip.pos_x === 'number' && Number.isFinite(clip.pos_x) ? clip.pos_x : 0,
    TIMELINE_LIMITS.VIDEO_POS_OFFSET[0],
    TIMELINE_LIMITS.VIDEO_POS_OFFSET[1],
  );
  const posY = clamp(
    typeof clip.pos_y === 'number' && Number.isFinite(clip.pos_y) ? clip.pos_y : 0,
    TIMELINE_LIMITS.VIDEO_POS_OFFSET[0],
    TIMELINE_LIMITS.VIDEO_POS_OFFSET[1],
  );
  const p = clamp(progress, 0, 1);
  const motion = clip.motion ?? 'none';

  let mScale = 1;
  let mDx = 0;
  let mDy = 0;
  let mRot = 0;
  switch (motion) {
    case 'ken_burns_in':
      mScale = 1 + 0.12 * p;
      break;
    case 'ken_burns_out':
      mScale = 1.12 - 0.12 * p;
      break;
    case 'pan_left':
      mScale = 1.12;
      mDx = -5.35 + 10.7 * p;
      break;
    case 'pan_right':
      mScale = 1.12;
      mDx = 5.35 - 10.7 * p;
      break;
    case 'shake':
      mScale = 1.05;
      mDx = Math.sin(localTime * 19.3) * 0.9 + Math.cos(localTime * 11.7) * 0.5;
      mDy = Math.cos(localTime * 16.1) * 0.7 + Math.sin(localTime * 9.3) * 0.4;
      mRot = Math.sin(localTime * 13.7) * 0.45;
      break;
    case 'none':
    default:
      break;
  }

  const totalScale = baseScale * mScale;
  const frameTxPct = totalScale > 1.001 ? -posX * ((totalScale - 1) / 2) * 100 : 0;
  const frameTyPct = totalScale > 1.001 ? -posY * ((totalScale - 1) / 2) * 100 : 0;
  const totalTx = frameTxPct + mDx;
  const totalTy = frameTyPct + mDy;

  if (
    totalScale <= 1.001 &&
    Math.abs(totalTx) < 0.01 &&
    Math.abs(totalTy) < 0.01 &&
    Math.abs(mRot) < 0.01
  ) {
    return 'none';
  }
  const rotSuffix = Math.abs(mRot) >= 0.01 ? ` rotate(${mRot.toFixed(3)}deg)` : '';
  return `translate(${totalTx.toFixed(3)}%, ${totalTy.toFixed(3)}%) scale(${totalScale.toFixed(4)})${rotSuffix}`;
}

const HIGHLIGHT_TOKEN_RE = /\*\*([^*\r\n]{1,200}?)\*\*/g;

export function renderSubtitleWithHighlights(
  rawText: string,
  preset: TimelineSubtitlePreset,
  customHighlightColor?: string,
): ReactNode {
  if (!rawText || !rawText.includes('**')) return rawText;
  const highlightColor =
    customHighlightColor ?? (preset === 'bold_short' ? '#FFFFFF' : '#FFE14D');
  const parts: ReactNode[] = [];
  HIGHLIGHT_TOKEN_RE.lastIndex = 0;
  let lastIndex = 0;
  let match: RegExpExecArray | null;
  let keyIdx = 0;

  while ((match = HIGHLIGHT_TOKEN_RE.exec(rawText)) !== null) {
    if (match.index > lastIndex) {
      parts.push(rawText.slice(lastIndex, match.index));
    }
    parts.push(
      <span
        key={`hl_${keyIdx++}`}
        style={{ color: highlightColor, fontWeight: 800 }}
      >
        {match[1]}
      </span>,
    );
    lastIndex = match.index + match[0].length;
  }

  if (parts.length === 0) return rawText;
  if (lastIndex < rawText.length) {
    parts.push(rawText.slice(lastIndex));
  }
  return parts;
}

function parseRatio(raw: string): number {
  const m = raw.match(/^(\d+(?:\.\d+)?)\s*[:/x]\s*(\d+(?:\.\d+)?)$/);
  if (!m) return 16 / 9;
  const w = Number(m[1]);
  const h = Number(m[2]);
  return w > 0 && h > 0 ? w / h : 16 / 9;
}

const PRESET_WRAP_CLS: Record<TimelineSubtitlePreset, string> = {
  cinema_clean: 'inset-x-[4%] bottom-[7%] justify-center',
  classic_box: 'inset-x-[4%] bottom-[6%] justify-center',
  bold_short: 'inset-x-[3.5%] bottom-[18%] justify-center',
  bold_short_white: 'inset-x-[3.5%] bottom-[18%] justify-center',
  top_caption: 'inset-x-[4%] top-[6%] justify-center',
};

function presetTextStyle(
  preset: TimelineSubtitlePreset,
  stageH: number,
  stageW: number,
): React.CSSProperties {
  const base = Math.max(
    11,
    Math.min(stageH * 0.045, stageW > 0 ? stageW * 0.052 : stageH * 0.045),
  );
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
  const videoAWrapRef = useRef<HTMLDivElement | null>(null);
  const videoBWrapRef = useRef<HTMLDivElement | null>(null);
  const [stageSize, setStageSize] = useState({ w: 0, h: 0 });
  const [showSubs, setShowSubs] = useState(true);
  const [cueText, setCueText] = useState('');
  const lastCueText = useRef('');
  const [proxy, setProxy] = useState<{ id: string; session: number; seq: number } | null>(null);
  const proxyJobId = proxy?.id;
  const proxyCurrent = proxy && proxy.session === state.getSessionEpoch() && proxy.seq === state.getSeq();
  const openedProxy = useRef<string | null>(null);
  const [proxyStarting, setProxyStarting] = useState(false);
  const [proxyOpen, setProxyOpen] = useState(false);
  const proxyJob = useRuntimeStore(s => {
    const local = proxyJobId ? s.timelineRenderJobs[proxyJobId] : undefined;
    if (local && local.canvas_id === canvasId) return local;
    // Reopening the project can expose progress and cancellation, never an
    // auto-playing file from a previous editing session.
    const restoredId = state.nodeId ? Object.values(s.timelineSubscriptions).find(t =>
      t.canvas_id === canvasId && t.client_timeline_node_id === state.nodeId && t.quality === 'proxy'
    )?.job_id : undefined;
    return restoredId ? s.timelineRenderJobs[restoredId] : undefined;
  });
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

  // Timecode + subtitle overlay + video zoom/motion preview driven by the playback clock (0 extra React renders/frame)
  const cues = spec.subtitle?.cues;
  const cuesRef = useRef(cues);
  cuesRef.current = cues;
  const liveSpecRef = useRef(spec);
  liveSpecRef.current = spec;
  const liveLayoutRef = useRef(layout);
  liveLayoutRef.current = layout;

  const syncVideoZoomTransforms = useCallback(
    (t: number) => {
      const curSpec = liveSpecRef.current;
      const curLayout = liveLayoutRef.current;
      const pairs: [HTMLVideoElement | null, HTMLDivElement | null][] = [
        [videoARef.current, videoAWrapRef.current],
        [videoBRef.current, videoBWrapRef.current],
      ];
      if (curLayout.clips.length === 0 || curSpec.video_clips.length === 0) {
        for (const [, wrap] of pairs) {
          if (wrap) wrap.style.transform = 'none';
        }
        return;
      }

      const tt = Math.min(t, Math.max(0, curLayout.total_duration_sec - 0.001));
      const ownerIdx = findClipIndexAt(curLayout, tt);
      if (ownerIdx < 0) return;
      const ownerClip = curSpec.video_clips[ownerIdx];
      const ownerLay = curLayout.clips[ownerIdx];
      const outIdx =
        ownerIdx > 0 && tt < curLayout.clips[ownerIdx - 1].end_sec ? ownerIdx - 1 : -1;
      const outClip = outIdx >= 0 ? curSpec.video_clips[outIdx] : null;
      const outLay = outIdx >= 0 ? curLayout.clips[outIdx] : null;

      for (const [el, wrap] of pairs) {
        if (!el || !wrap) continue;
        wrap.style.zIndex = el.style.zIndex || '1';
        const visible = el.style.opacity !== '0';
        // Avoid double-scaling if upstream playback engine already placed scale() on <video>
        if (!visible || el.style.transform.includes('scale(')) {
          wrap.style.transform = 'none';
          continue;
        }
        const isOwnerEl = el.style.zIndex === '2' || !outClip || !outLay;
        const targetClip = isOwnerEl ? ownerClip : outClip;
        const targetLay = isOwnerEl ? ownerLay : outLay;
        if (!targetClip || !targetLay || targetClip.media_type === 'image') {
          wrap.style.transform = 'none';
          continue;
        }
        const localTime = Math.max(0, tt - targetLay.start_sec);
        const progress = clamp(
          localTime / Math.max(0.001, targetLay.effective_duration_sec),
          0,
          1,
        );
        wrap.style.transform = computeVideoClipZoomMotionTransform(
          targetClip,
          progress,
          localTime,
        );
      }
    },
    [videoARef, videoBRef],
  );

  useEffect(() => {
    return playback.subscribe((t) => {
      if (timecodeRef.current) timecodeRef.current.textContent = formatTimecode(t);
      syncVideoZoomTransforms(t);
      const cue = cuesRef.current ? activeCueAt(cuesRef.current, t) : null;
      const text = cue?.text ?? '';
      if (text !== lastCueText.current) {
        lastCueText.current = text;
        setCueText(text);
      }
    });
  }, [playback, syncVideoZoomTransforms]);

  // Re-evaluate cue & video zoom transform when spec/layout/cues change while paused
  useEffect(() => {
    const t = playback.getTime();
    const cue = cues ? activeCueAt(cues, t) : null;
    lastCueText.current = cue?.text ?? '';
    setCueText(lastCueText.current);
    const raf = window.requestAnimationFrame(() => {
      syncVideoZoomTransforms(playback.getTime());
    });
    return () => window.cancelAnimationFrame(raf);
  }, [cues, spec, layout, playback, syncVideoZoomTransforms]);

  // Re-run zoom/motion wrapper transform whenever videoA/videoB inline style swaps (including async seek swaps while paused)
  useEffect(() => {
    if (typeof MutationObserver === 'undefined') return;
    const vidA = videoARef.current;
    const vidB = videoBRef.current;
    if (!vidA && !vidB) return;
    const observer = new MutationObserver(() => {
      syncVideoZoomTransforms(playback.getTime());
    });
    if (vidA) observer.observe(vidA, { attributes: true, attributeFilter: ['style'] });
    if (vidB) observer.observe(vidB, { attributes: true, attributeFilter: ['style'] });
    return () => observer.disconnect();
  }, [videoARef, videoBRef, playback, syncVideoZoomTransforms]);

  useEffect(() => {
    if (playback.isPlaying || !proxyCurrent) setProxyOpen(false);
  }, [playback.isPlaying, proxyCurrent]);

  // Opening is a one-time transition. Re-renders, closing the overlay, or
  // changing the edit while a proxy is running cannot reopen an older cut.
  useEffect(() => {
    if (!proxyJob || !isTerminalTimelineJobStatus(proxyJob.status) ||
        openedProxy.current === proxyJob.job_id) return;
    openedProxy.current = proxyJob.job_id;
    if (proxyCurrent && proxyJob.status === 'done' && proxyJob.result?.url) {
      playback.pause();
      setProxyOpen(true);
    } else {
      if (proxyCurrent && proxyJob.status === 'failed') showToast(proxyJob.error || '精确预览渲染失败', 'warning');
      setProxy(null);
    }
  }, [proxyJob, proxyCurrent, playback, showToast]);

  const proxyBusy =
    proxyStarting || Boolean(proxyJob && !isTerminalTimelineJobStatus(proxyJob.status));

  const startProxy = async () => {
    if (!canvasId || proxyBusy) return;
    const issues = validateSpecForRender(spec, layout);
    if (issues.length > 0) {
      showToast(issues[0], 'warning');
      return;
    }
    const origin = timelineOrigin(canvasId, state.draftJobs);
    const session = state.getSessionEpoch();
    const seq = state.getSeq();
    const current = () => origin.current() && session === state.getSessionEpoch();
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
        client_revision_label: 'r' + state.baseRevision + (state.dirty ? '-编辑中' : ''),
      };
      if (!origin.track(job) || !current()) return;
      setProxy({ id: res.job_id, session, seq });
      setProxyOpen(false);
    } catch (err) {
      if (current()) showToast(err instanceof Error ? err.message : '精确预览提交失败', 'warning');
    } finally {
      if (current()) setProxyStarting(false);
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
  const proxyUrl = proxyCurrent && proxyOpen && proxyJob?.status === 'done' ? proxyJob.result?.url : '';

  return (
    <div className="flex min-h-0 min-w-0 flex-1 flex-col gap-2">
      <div ref={wrapRef} className="relative flex min-h-0 flex-1 items-center justify-center">
        <div
          style={{ width: stageSize.w, height: stageSize.h }}
          onClick={() => !proxyUrl && playback.toggle()}
          className="relative overflow-hidden rounded-[10px] border border-line bg-black [color-scheme:dark] cursor-pointer"
        >
          <div
            ref={videoAWrapRef}
            className="pointer-events-none absolute inset-0 origin-center will-change-transform"
          >
            <video
              ref={videoARef}
              playsInline
              preload="auto"
              muted
              className="absolute inset-0 h-full w-full object-contain will-change-[opacity,transform]"
            />
          </div>
          <div
            ref={videoBWrapRef}
            className="pointer-events-none absolute inset-0 origin-center will-change-transform"
          >
            <video
              ref={videoBRef}
              playsInline
              preload="auto"
              muted
              className="absolute inset-0 h-full w-full object-contain will-change-[opacity,transform]"
            />
          </div>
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
                style={{
                  ...presetTextStyle(preset, stageSize.h, stageSize.w),
                  textWrap: 'balance',
                  lineBreak: 'strict',
                }}
                className="max-w-[96%] px-1 text-center leading-snug whitespace-pre-wrap text-balance"
              >
                {renderSubtitleWithHighlights(cueText, preset)}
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
            onClick={() => {
              if (proxyCurrent && proxyJob?.status === 'done' && proxyJob.result?.url && !proxyOpen) {
                playback.pause();
                setProxyOpen(true);
              } else void startProxy();
            }}
            disabled={!isAuthenticated || !canvasId || spec.video_clips.length === 0 || proxyBusy}
            title="服务端快速渲染 480P 代理预览：转场、增益、字幕与成片完全一致"
            icon={proxyBusy ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Sparkles className="h-3.5 w-3.5" />}
          >
            {proxyBusy
              ? `渲染中 ${Math.round(proxyJob?.progress ?? 0)}%`
              : proxyCurrent && proxyJob?.status === 'done' && !proxyOpen
                ? '重看精确预览'
                : '精确预览(480P)'}
          </Button>
          {proxyBusy && proxyJob && !proxyStarting && (
            <button
              type="button"
              disabled={proxyJob?.client_cancelling}
              onClick={() => void requestTimelineCancel(proxyJob)}
              title="取消精确预览渲染"
              className="inline-flex items-center gap-0.5 text-[11px] text-danger hover:underline cursor-pointer"
            >
              <X className="h-3 w-3" />
              {proxyJob?.client_cancelling ? '取消中…' : '取消'}
            </button>
          )}
        </div>
      </div>
    </div>
  );
}
