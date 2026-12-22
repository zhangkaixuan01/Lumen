import {
  type DragEvent as ReactDragEvent,
  memo,
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from 'react';
import { createPortal } from 'react-dom';
import {
  AlertTriangle,
  ArrowRightLeft,
  Captions,
  Eye,
  EyeOff,
  Film,
  Keyboard,
  Link2,
  Magnet,
  Maximize2,
  Mic,
  Music,
  Plus,
  RefreshCw,
  Scissors,
  Sparkles,
  Trash2,
  VolumeX,
  ZoomIn,
  ZoomOut,
} from 'lucide-react';
import { Button, Chip, IconButton, Slider, Tooltip } from '@/components/ui';
import { useEscapeLayer } from '@/hooks/useEscapeLayer';
import { LAYERS } from '@/lib/layers';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import { buildDropAction, type StudioDragPayload } from './dropActions';
import {
  addCueAt,
  moveItemStart,
  removeOfflineItems,
  removeSelected,
  reorderVideo,
  setTransition,
  toggleMuteSelected,
  updateAudioClip,
  updateCue,
  updateVideoClip,
} from './timelineActions';
import {
  audioClipDuration,
  clamp,
  collectSnapTargets,
  computeTimelineLayout,
  findClipIndexAt,
  formatSec,
  formatTimecode,
  isXfade,
  realignUpdatedRefs,
  round2,
  round3,
  snapTime,
  splitVideoClip,
} from './timelineMath';
import {
  TIMELINE_DND_MIME,
  useTimelineStudio,
} from './TimelineStudioContext';
import { renderSubtitleWithHighlights } from './PreviewStage';
import {
  IMAGE_MOTION_OPTIONS,
  TIMELINE_LIMITS,
  type TimelineSfxClip,
  type TimelineSubtitleCue,
  type TimelineTrackId,
  type TimelineTransitionType,
  type TimelineVideoClip,
  type TimelineVoiceClip,
  TRANSITION_OPTIONS,
} from './types';

const HEADER_W = 140;
const PPS_MIN = 12;
const PPS_MAX = 220;
const PPS_DEFAULT = 52;
const RULER_H = 28;
const T1_H = 34;
const V1_H = 62;
const A1_H = 44;
const SFX_LANE_H = 28;
const SFX_SINGLE_ROW_H = 32;
const A3_H = 40;

/* ------------------------------------------------------------------ */
/* Waveform Canvas (20 peaks/sec quantized 0..255 + BGM loop + fades)  */
/* ------------------------------------------------------------------ */

interface WaveformCanvasProps {
  peaks?: number[];
  peaksPerSec?: number;
  inSec: number;
  displayDurationSec: number;
  sourceDurationSec?: number | null;
  loop?: boolean;
  fadeInSec?: number;
  fadeOutSec?: number;
  color: string;
  seedKey?: string;
  muted?: boolean;
}

function hashSeed(str: string): number {
  let h = 2166136261;
  for (let i = 0; i < str.length; i += 1) {
    h ^= str.charCodeAt(i);
    h = Math.imul(h, 16777619);
  }
  return h >>> 0;
}

const WaveformCanvas = memo(function WaveformCanvas({
  peaks,
  peaksPerSec = 20,
  inSec,
  displayDurationSec,
  sourceDurationSec,
  loop = false,
  fadeInSec = 0,
  fadeOutSec = 0,
  color,
  seedKey = 'sfx',
  muted = false,
}: WaveformCanvasProps) {
  const canvasRef = useRef<HTMLCanvasElement | null>(null);

  useLayoutEffect(() => {
    const cvs = canvasRef.current;
    if (!cvs) return;
    const rect = cvs.getBoundingClientRect();
    const cssW = Math.max(1, Math.floor(rect.width));
    const cssH = Math.max(1, Math.floor(rect.height));
    const dpr = typeof window !== 'undefined' ? Math.min(2, window.devicePixelRatio || 1) : 1;
    const pxW = Math.min(4096, Math.max(1, Math.floor(cssW * dpr)));
    const pxH = Math.min(256, Math.max(1, Math.floor(cssH * dpr)));
    if (cvs.width !== pxW) cvs.width = pxW;
    if (cvs.height !== pxH) cvs.height = pxH;
    const ctx = cvs.getContext('2d');
    if (!ctx) return;

    ctx.clearRect(0, 0, pxW, pxH);
    if (displayDurationSec <= 0.01) return;

    const hasRealPeaks = Array.isArray(peaks) && peaks.length > 0;
    const pps = peaksPerSec > 0 ? peaksPerSec : 20;
    const inferredSrcDur =
      sourceDurationSec && sourceDurationSec > 0
        ? sourceDurationSec
        : hasRealPeaks
          ? peaks!.length / pps
          : displayDurationSec;

    const barStep = Math.max(2, Math.round(2.5 * dpr));
    const barW = Math.max(1, barStep - Math.round(1 * dpr));
    const midY = pxH / 2;
    const maxAmp = pxH * 0.44;
    const seed = hashSeed(seedKey);

    ctx.fillStyle = color;
    ctx.globalAlpha = muted ? 0.25 : 0.72;

    const sampleAtSourceSec = (srcSec: number): number => {
      if (srcSec < 0) return 0;
      if (hasRealPeaks) {
        const idx = Math.floor(srcSec * pps);
        if (idx < 0 || idx >= peaks!.length) return 0;
        return clamp(peaks![idx] / 255, 0.04, 1);
      }
      // Deterministic procedural silhouette for builtin SFX or while anchors load
      const norm = clamp(srcSec / Math.max(0.15, inferredSrcDur), 0, 1);
      const env = Math.sin(Math.PI * Math.pow(norm, 0.65));
      const bucket = Math.floor(srcSec * 24);
      const pseudo = (((bucket * 2654435761) ^ seed) >>> 0) / 4294967295;
      return clamp(0.14 + env * (0.35 + 0.55 * pseudo), 0.06, 0.95);
    };

    const firstPassLen = Math.max(0, inferredSrcDur - inSec);

    for (let x = 0; x < pxW; x += barStep) {
      const tlOffset = ((x + barW * 0.5) / pxW) * displayDurationSec;
      let srcT = -1;
      if (loop && inferredSrcDur > 0.05) {
        // W1 BGM loop model: first pass plays [in_sec, dur), subsequent passes play [0, dur)
        if (tlOffset < firstPassLen) {
          srcT = inSec + tlOffset;
        } else {
          srcT = (tlOffset - firstPassLen) % inferredSrcDur;
        }
      } else {
        const cand = inSec + tlOffset;
        if (!inferredSrcDur || cand <= inferredSrcDur + 0.02) {
          srcT = cand;
        }
      }
      if (srcT < 0) continue;

      let amp = sampleAtSourceSec(srcT);
      if (fadeInSec > 0.01 && tlOffset < fadeInSec) {
        amp *= clamp(tlOffset / fadeInSec, 0.05, 1);
      }
      if (fadeOutSec > 0.01 && tlOffset > displayDurationSec - fadeOutSec) {
        amp *= clamp((displayDurationSec - tlOffset) / fadeOutSec, 0.05, 1);
      }

      const h = Math.max(1.5 * dpr, amp * maxAmp * 2);
      ctx.fillRect(x, midY - h / 2, barW, h);
    }

    // Fade envelope guide curves
    if (!muted && (fadeInSec > 0.02 || fadeOutSec > 0.02)) {
      ctx.globalAlpha = 0.45;
      ctx.strokeStyle = '#ffffff';
      ctx.lineWidth = Math.max(1, 1.1 * dpr);
      if (fadeInSec > 0.02) {
        const fx = clamp((fadeInSec / displayDurationSec) * pxW, 2, pxW);
        ctx.beginPath();
        ctx.moveTo(0, pxH - 2);
        ctx.quadraticCurveTo(fx * 0.45, pxH * 0.35, fx, 3);
        ctx.stroke();
      }
      if (fadeOutSec > 0.02) {
        const fx = clamp(((displayDurationSec - fadeOutSec) / displayDurationSec) * pxW, 0, pxW - 2);
        ctx.beginPath();
        ctx.moveTo(fx, 3);
        ctx.quadraticCurveTo(fx + (pxW - fx) * 0.55, pxH * 0.35, pxW, pxH - 2);
        ctx.stroke();
      }
    }
  }, [
    peaks,
    peaksPerSec,
    inSec,
    displayDurationSec,
    sourceDurationSec,
    loop,
    fadeInSec,
    fadeOutSec,
    color,
    seedKey,
    muted,
  ]);

  return (
    <canvas
      ref={canvasRef}
      className="pointer-events-none absolute inset-x-0 inset-y-0.5 h-[calc(100%-4px)] w-full"
    />
  );
});

/* ------------------------------------------------------------------ */
/* Ruler tick interval calculation                                     */
/* ------------------------------------------------------------------ */

function pickRulerIntervals(pps: number): { major: number; minor: number } {
  const candidates = [0.5, 1, 2, 5, 10, 15, 30, 60, 120];
  const major = candidates.find((c) => c * pps >= 72) ?? 120;
  const minor = major >= 10 ? major / 5 : major >= 2 ? major / 4 : major / 5;
  return { major, minor };
}

/* ------------------------------------------------------------------ */
/* Drag interaction types                                              */
/* ------------------------------------------------------------------ */

type DragSession =
  | { kind: 'scrub' }
  | {
      kind: 'video-trim-in' | 'video-trim-out';
      clipId: string;
      isImage?: boolean;
      startX: number;
      origIn: number;
      origOut: number;
      speed: number;
      sourceDuration: number | null;
      origStartSec: number;
      origEndSec: number;
      snapTargets: number[];
    }
  | {
      kind: 'video-reorder';
      clipId: string;
      fromIndex: number;
      startX: number;
      moved: boolean;
    }
  | {
      kind: 'audio-move';
      track: 'voice' | 'sfx';
      clipId: string;
      startX: number;
      startY: number;
      origStart: number;
      duration: number;
      origLane: number;
      moved: boolean;
      snapTargets: number[];
    }
  | {
      kind: 'audio-trim-in' | 'audio-trim-out';
      track: 'voice' | 'sfx';
      clipId: string;
      startX: number;
      origStart: number;
      origIn: number;
      origOut: number;
      sourceDuration: number | null;
      snapTargets: number[];
    }
  | {
      kind: 'cue-move' | 'cue-trim-in' | 'cue-trim-out';
      cueId: string;
      startX: number;
      origStart: number;
      origEnd: number;
      moved: boolean;
      snapTargets: number[];
    };

type DragPreview =
  | { kind: 'video-trim'; clipId: string; in_sec: number; out_sec: number }
  | { kind: 'video-reorder'; clipId: string; fromIndex: number; insertIndex: number }
  | { kind: 'audio'; track: 'voice' | 'sfx'; clipId: string; start_sec: number; in_sec: number; out_sec: number; lane: number }
  | { kind: 'cue'; cueId: string; start_sec: number; end_sec: number }
  | null;

interface TransitionPopoverState {
  clipId: string;
  anchorRect: { top: number; left: number; bottom: number; width: number };
}

/* ------------------------------------------------------------------ */
/* TimelineTracksPanel                                                 */
/* ------------------------------------------------------------------ */

export function TimelineTracksPanel() {
  const studio = useTimelineStudio();
  const {
    state,
    playback,
    resolveMedia,
    mediaStatus,
    markers,
    anchorsByNode,
    textNodes,
    runAction,
    notify,
    hotkeysBlocked,
  } = studio;
  const { spec, layout, selection, setSelection, trackMix, toggleTrackMute, toggleTrackSolo } = state;

  const [pps, setPps] = useState(PPS_DEFAULT);
  const [snapEnabled, setSnapEnabled] = useState(true);
  const [dragPreview, setDragPreview] = useState<DragPreview>(null);
  const [snapGuideSec, setSnapGuideSec] = useState<number | null>(null);
  const [dropHover, setDropHover] = useState<{
    track: TimelineTrackId;
    lane?: number;
    insertIndex?: number;
  } | null>(null);
  const [transitionMenu, setTransitionMenu] = useState<TransitionPopoverState | null>(null);

  const scrollRef = useRef<HTMLDivElement | null>(null);
  const tracksAreaRef = useRef<HTMLDivElement | null>(null);
  const a2TrackRef = useRef<HTMLDivElement | null>(null);
  const playheadRef = useRef<HTMLDivElement | null>(null);
  const transitionPopRef = useRef<HTMLDivElement | null>(null);

  const ppsRef = useRef(pps);
  ppsRef.current = pps;
  const snapEnabledRef = useRef(snapEnabled);
  snapEnabledRef.current = snapEnabled;
  const dragSessionRef = useRef<DragSession | null>(null);
  const dragPreviewRef = useRef<DragPreview>(null);
  dragPreviewRef.current = dragPreview;
  const dragRafRef = useRef<number | null>(null);
  const dragCleanupRef = useRef<(() => void) | null>(null);
  const initialFitDoneRef = useRef<string | null>(null);

  useEffect(() => {
    return () => {
      dragCleanupRef.current?.();
      dragCleanupRef.current = null;
    };
  }, []);

  // Sync playhead needle DOM directly from master playback clock (60fps, 0 React re-renders)
  const syncPlayheadDom = useCallback((t: number) => {
    const el = playheadRef.current;
    if (!el) return;
    const x = Math.max(0, t * ppsRef.current);
    el.style.transform = `translate3d(${x}px, 0, 0)`;

    if (playback.isPlaying) {
      const scroller = scrollRef.current;
      if (scroller) {
        const viewW = Math.max(100, scroller.clientWidth - HEADER_W);
        const relX = x - scroller.scrollLeft;
        if (relX > viewW - 44) {
          scroller.scrollLeft = Math.max(0, x - viewW * 0.25);
        }
      }
    }
  }, [playback.isPlaying]);

  useEffect(() => {
    return playback.subscribe(syncPlayheadDom);
  }, [playback, syncPlayheadDom]);

  useLayoutEffect(() => {
    syncPlayheadDom(playback.getTime());
  }, [pps, playback, syncPlayheadDom]);

  // Fit timeline to viewport width
  const fitToViewport = useCallback(() => {
    const scroller = scrollRef.current;
    if (!scroller) return;
    const availW = Math.max(240, scroller.clientWidth - HEADER_W - 56);
    const dur = Math.max(4, layout.total_duration_sec || 10);
    const next = clamp(Math.round(availW / dur), PPS_MIN, 160);
    setPps(next);
    scroller.scrollLeft = 0;
  }, [layout.total_duration_sec]);

  // Auto-fit once when a new timeline loads
  const loadKey = `${state.loaded ? '1' : '0'}:${state.nodeId ?? 'draft'}`;
  useEffect(() => {
    if (!state.loaded || layout.total_duration_sec <= 0) return;
    if (initialFitDoneRef.current === loadKey) return;
    initialFitDoneRef.current = loadKey;
    const id = requestAnimationFrame(() => fitToViewport());
    return () => cancelAnimationFrame(id);
  }, [state.loaded, loadKey, layout.total_duration_sec, fitToViewport]);

  // Ctrl + Wheel zoom anchored at mouse cursor
  useEffect(() => {
    const scroller = scrollRef.current;
    if (!scroller) return;
    const onWheel = (e: WheelEvent) => {
      if (!(e.ctrlKey || e.metaKey)) return;
      e.preventDefault();
      const rect = scroller.getBoundingClientRect();
      const cursorInTrack = Math.max(0, e.clientX - rect.left - HEADER_W + scroller.scrollLeft);
      const anchorSec = cursorInTrack / ppsRef.current;
      const factor = e.deltaY < 0 ? 1.16 : 1 / 1.16;
      const next = clamp(Math.round(ppsRef.current * factor), PPS_MIN, PPS_MAX);
      if (next === ppsRef.current) return;
      ppsRef.current = next;
      setPps(next);
      requestAnimationFrame(() => {
        const nextX = anchorSec * next;
        const offsetFromTrackLeft = Math.max(0, e.clientX - rect.left - HEADER_W);
        scroller.scrollLeft = Math.max(0, nextX - offsetFromTrackLeft);
      });
    };
    scroller.addEventListener('wheel', onWheel, { passive: false });
    return () => scroller.removeEventListener('wheel', onWheel);
  }, []);

  const clientXToSec = useCallback((clientX: number): number => {
    const scroller = scrollRef.current;
    if (!scroller) return 0;
    const rect = scroller.getBoundingClientRect();
    const px = clientX - rect.left - HEADER_W + scroller.scrollLeft;
    return Math.max(0, px / ppsRef.current);
  }, []);

  /* -------------------------- Actions & Hotkeys -------------------------- */

  const handleSplitAtPlayhead = useCallback(() => {
    const t = playback.getTime();
    let targetClipId: string | null = null;
    if (selection?.kind === 'video') {
      const lay = layout.by_id[selection.id];
      if (lay && t > lay.start_sec && t < lay.end_sec) {
        targetClipId = selection.id;
      }
    }
    if (!targetClipId) {
      const idx = findClipIndexAt(layout, t);
      if (idx >= 0 && layout.clips[idx]) {
        targetClipId = layout.clips[idx].clip_id;
      }
    }
    if (!targetClipId) {
      notify('播放头位置没有可切分的视频镜头', 'warning');
      return;
    }
    const cid = targetClipId;
    runAction((s) => {
      const res = splitVideoClip(s, cid, t);
      if ('error' in res) return res;
      if (res.warnings.length > 0) notify(res.warnings[0], 'info');
      return { spec: res.spec };
    });
  }, [layout, notify, playback, runAction, selection]);

  const handleAddCueAtPlayhead = useCallback(() => {
    const at = playback.getTime();
    runAction((s) => addCueAt(s, s === spec ? layout : computeTimelineLayout(s), at, '新字幕'));
  }, [layout, playback, runAction, spec]);

  // Keyboard shortcuts while modal is open
  useEffect(() => {
    const NON_TEXT_INPUT_TYPES = new Set(['range', 'checkbox', 'radio', 'button']);
    const onKeyDown = (e: KeyboardEvent) => {
      if (!useRuntimeStore.getState().storyboardOpen || hotkeysBlocked) return;
      if (e.defaultPrevented || e.isComposing || e.keyCode === 229) return;
      const target = e.target as HTMLElement | null;
      const isRangeInput =
        target instanceof HTMLInputElement && target.type.toLowerCase() === 'range';
      const inEditable =
        (target instanceof HTMLInputElement &&
          !NON_TEXT_INPUT_TYPES.has(target.type.toLowerCase())) ||
        target instanceof HTMLTextAreaElement ||
        target instanceof HTMLSelectElement ||
        Boolean(target?.isContentEditable);
      if (inEditable) return;

      const mod = e.ctrlKey || e.metaKey;
      const key = e.key;
      const lower = key.toLowerCase();

      // Always prevent default on Space so focused buttons inside the modal don't re-click
      if (e.code === 'Space' || key === ' ') {
        e.preventDefault();
        if (!mod && !e.altKey) {
          playback.toggle();
        }
        return;
      }

      // Undo / Redo
      if (mod && !e.altKey && lower === 'z') {
        e.preventDefault();
        if (e.shiftKey) state.redo();
        else state.undo();
        return;
      }
      if (mod && !e.altKey && lower === 'y') {
        e.preventDefault();
        state.redo();
        return;
      }

      // Zoom +/- (with or without Ctrl)
      if (!e.altKey && (key === '+' || key === '=')) {
        e.preventDefault();
        setPps((p) => clamp(Math.round(p * 1.2), PPS_MIN, PPS_MAX));
        return;
      }
      if (!e.altKey && (key === '-' || key === '_')) {
        e.preventDefault();
        setPps((p) => clamp(Math.round(p / 1.2), PPS_MIN, PPS_MAX));
        return;
      }

      if (mod || e.altKey) return;

      if (lower === 'k') {
        e.preventDefault();
        playback.pause();
      } else if (lower === 'l') {
        e.preventDefault();
        if (!playback.isPlaying) playback.play();
        else playback.seek(playback.getTime() + 1);
      } else if (lower === 'j') {
        e.preventDefault();
        playback.pause();
        playback.seek(playback.getTime() - 1);
      } else if (key === 'ArrowLeft') {
        if (isRangeInput) return;
        e.preventDefault();
        playback.seek(playback.getTime() - (e.shiftKey ? 1 : 0.1));
      } else if (key === 'ArrowRight') {
        if (isRangeInput) return;
        e.preventDefault();
        playback.seek(playback.getTime() + (e.shiftKey ? 1 : 0.1));
      } else if (lower === 's') {
        e.preventDefault();
        handleSplitAtPlayhead();
      } else if (key === 'Delete' || key === 'Backspace') {
        if (state.selection) {
          e.preventDefault();
          runAction((s) => removeSelected(s, state.selection));
        }
      } else if (lower === 'm') {
        if (state.selection) {
          e.preventDefault();
          runAction((s) => toggleMuteSelected(s, state.selection));
        }
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [handleSplitAtPlayhead, hotkeysBlocked, playback, runAction, state]);

  /* -------------------------- Pointer Drag Engine -------------------------- */

  const startDragSession = useCallback(
    (session: DragSession, initialClientX?: number) => {
      dragCleanupRef.current?.();
      dragCleanupRef.current = null;
      dragSessionRef.current = session;
      if (session.kind === 'scrub' && initialClientX !== undefined) {
        playback.pause();
        playback.seek(clientXToSec(initialClientX), { scrub: true });
      }

      let latestEvent: PointerEvent | null = null;

      const applyMove = (ev: PointerEvent) => {
        const cur = dragSessionRef.current;
        if (!cur) return;
        const curPps = ppsRef.current;
        const threshold = 7 / curPps;
        const doSnap = snapEnabledRef.current && !ev.altKey;

        if (cur.kind === 'scrub') {
          const rawT = clientXToSec(ev.clientX);
          playback.seek(Math.min(rawT, Math.max(0, layout.total_duration_sec)), { scrub: true });
          return;
        }

        if (cur.kind === 'video-trim-in') {
          const dt = (ev.clientX - cur.startX) / curPps;
          let effDt = dt;
          let guide: number | null = null;
          if (doSnap) {
            const sn = snapTime(cur.origStartSec + dt, cur.snapTargets, threshold);
            effDt = sn.t - cur.origStartSec;
            guide = sn.target;
          }
          const newIn = round3(
            clamp(
              cur.origIn + effDt * cur.speed,
              0,
              cur.origOut - TIMELINE_LIMITS.MIN_SOURCE_SPAN,
            ),
          );
          setSnapGuideSec(guide);
          setDragPreview({ kind: 'video-trim', clipId: cur.clipId, in_sec: newIn, out_sec: cur.origOut });
          return;
        }

        if (cur.kind === 'video-trim-out') {
          const dt = (ev.clientX - cur.startX) / curPps;
          let effDt = dt;
          let guide: number | null = null;
          if (doSnap) {
            const sn = snapTime(cur.origEndSec + dt, cur.snapTargets, threshold);
            effDt = sn.t - cur.origEndSec;
            guide = sn.target;
          }
          if (cur.isImage) {
            const newOut = round3(
              clamp(
                cur.origOut + effDt,
                TIMELINE_LIMITS.IMAGE_DURATION[0],
                TIMELINE_LIMITS.IMAGE_DURATION[1],
              ),
            );
            setSnapGuideSec(guide);
            setDragPreview({ kind: 'video-trim', clipId: cur.clipId, in_sec: 0, out_sec: newOut });
            return;
          }
          const maxOut =
            cur.sourceDuration && cur.sourceDuration > 0
              ? cur.sourceDuration
              : Math.max(cur.origOut + 30, TIMELINE_LIMITS.MAX_TOTAL_SEC);
          const newOut = round3(
            clamp(
              cur.origOut + effDt * cur.speed,
              cur.origIn + TIMELINE_LIMITS.MIN_SOURCE_SPAN,
              maxOut,
            ),
          );
          setSnapGuideSec(guide);
          setDragPreview({ kind: 'video-trim', clipId: cur.clipId, in_sec: cur.origIn, out_sec: newOut });
          return;
        }

        if (cur.kind === 'video-reorder') {
          if (!cur.moved && Math.abs(ev.clientX - cur.startX) < 6) return;
          cur.moved = true;
          const sec = clientXToSec(ev.clientX);
          let insertIdx = layout.clips.length;
          for (let i = 0; i < layout.clips.length; i += 1) {
            const mid = (layout.clips[i].start_sec + layout.clips[i].end_sec) / 2;
            if (sec < mid) {
              insertIdx = i;
              break;
            }
          }
          setDragPreview({
            kind: 'video-reorder',
            clipId: cur.clipId,
            fromIndex: cur.fromIndex,
            insertIndex: insertIdx,
          });
          return;
        }

        if (cur.kind === 'audio-move') {
          if (!cur.moved && Math.abs(ev.clientX - cur.startX) < 3 && Math.abs(ev.clientY - cur.startY) < 3) {
            return;
          }
          cur.moved = true;
          const rawStart = Math.max(0, cur.origStart + (ev.clientX - cur.startX) / curPps);
          let nextStart = round3(rawStart);
          let guide: number | null = null;
          if (doSnap) {
            const headSnap = snapTime(rawStart, cur.snapTargets, threshold);
            const tailSnap = snapTime(rawStart + cur.duration, cur.snapTargets, threshold);
            if (headSnap.target !== null && tailSnap.target !== null) {
              if (Math.abs(headSnap.t - rawStart) <= Math.abs(tailSnap.t - (rawStart + cur.duration))) {
                nextStart = headSnap.t;
                guide = headSnap.target;
              } else {
                nextStart = Math.max(0, round3(tailSnap.t - cur.duration));
                guide = tailSnap.target;
              }
            } else if (headSnap.target !== null) {
              nextStart = headSnap.t;
              guide = headSnap.target;
            } else if (tailSnap.target !== null) {
              nextStart = Math.max(0, round3(tailSnap.t - cur.duration));
              guide = tailSnap.target;
            } else {
              nextStart = headSnap.t;
            }
          }
          let lane = cur.origLane;
          if (cur.track === 'sfx' && a2TrackRef.current) {
            const r = a2TrackRef.current.getBoundingClientRect();
            lane = clamp(Math.floor((ev.clientY - r.top) / SFX_LANE_H), 0, TIMELINE_LIMITS.SFX_LANES - 1);
          }
          const origClip =
            cur.track === 'voice'
              ? spec.voice_clips.find((c) => c.clip_id === cur.clipId)
              : spec.sfx_clips.find((c) => c.clip_id === cur.clipId);
          setSnapGuideSec(guide);
          setDragPreview({
            kind: 'audio',
            track: cur.track,
            clipId: cur.clipId,
            start_sec: nextStart,
            in_sec: origClip?.in_sec ?? 0,
            out_sec: origClip?.out_sec ?? cur.duration,
            lane,
          });
          return;
        }

        if (cur.kind === 'audio-trim-in' || cur.kind === 'audio-trim-out') {
          const dt = (ev.clientX - cur.startX) / curPps;
          const origClip =
            cur.track === 'voice'
              ? spec.voice_clips.find((c) => c.clip_id === cur.clipId)
              : spec.sfx_clips.find((c) => c.clip_id === cur.clipId);
          const lane = origClip && 'lane' in origClip ? origClip.lane : 0;
          if (cur.kind === 'audio-trim-in') {
            let targetStart = Math.max(0, cur.origStart + dt);
            let guide: number | null = null;
            if (doSnap) {
              const sn = snapTime(targetStart, cur.snapTargets, threshold);
              targetStart = sn.t;
              guide = sn.target;
            }
            const maxShift = cur.origOut - cur.origIn - TIMELINE_LIMITS.MIN_SOURCE_SPAN;
            const shift = clamp(targetStart - cur.origStart, -cur.origIn, maxShift);
            setSnapGuideSec(guide);
            setDragPreview({
              kind: 'audio',
              track: cur.track,
              clipId: cur.clipId,
              start_sec: round3(Math.max(0, cur.origStart + shift)),
              in_sec: round3(cur.origIn + shift),
              out_sec: cur.origOut,
              lane,
            });
          } else {
            const origDur = cur.origOut - cur.origIn;
            let targetEnd = cur.origStart + origDur + dt;
            let guide: number | null = null;
            if (doSnap) {
              const sn = snapTime(targetEnd, cur.snapTargets, threshold);
              targetEnd = sn.t;
              guide = sn.target;
            }
            const maxOut =
              cur.sourceDuration && cur.sourceDuration > 0 ? cur.sourceDuration : cur.origOut + 60;
            const nextOut = round3(
              clamp(
                cur.origIn + (targetEnd - cur.origStart),
                cur.origIn + TIMELINE_LIMITS.MIN_SOURCE_SPAN,
                maxOut,
              ),
            );
            setSnapGuideSec(guide);
            setDragPreview({
              kind: 'audio',
              track: cur.track,
              clipId: cur.clipId,
              start_sec: cur.origStart,
              in_sec: cur.origIn,
              out_sec: nextOut,
              lane,
            });
          }
          return;
        }

        if (cur.kind === 'cue-move' || cur.kind === 'cue-trim-in' || cur.kind === 'cue-trim-out') {
          if (cur.kind === 'cue-move' && !cur.moved && Math.abs(ev.clientX - cur.startX) < 3) {
            return;
          }
          cur.moved = true;
          const dt = (ev.clientX - cur.startX) / curPps;
          const dur = Math.max(0.1, cur.origEnd - cur.origStart);
          let guide: number | null = null;
          if (cur.kind === 'cue-move') {
            let nextStart = Math.max(0, cur.origStart + dt);
            if (doSnap) {
              const sn = snapTime(nextStart, cur.snapTargets, threshold);
              nextStart = sn.t;
              guide = sn.target;
            }
            setSnapGuideSec(guide);
            setDragPreview({
              kind: 'cue',
              cueId: cur.cueId,
              start_sec: round3(nextStart),
              end_sec: round3(nextStart + dur),
            });
          } else if (cur.kind === 'cue-trim-in') {
            let nextStart = clamp(cur.origStart + dt, 0, cur.origEnd - 0.15);
            if (doSnap) {
              const sn = snapTime(nextStart, cur.snapTargets, threshold);
              nextStart = clamp(sn.t, 0, cur.origEnd - 0.15);
              guide = sn.target;
            }
            setSnapGuideSec(guide);
            setDragPreview({
              kind: 'cue',
              cueId: cur.cueId,
              start_sec: round3(nextStart),
              end_sec: cur.origEnd,
            });
          } else {
            let nextEnd = Math.max(cur.origStart + 0.15, cur.origEnd + dt);
            if (doSnap) {
              const sn = snapTime(nextEnd, cur.snapTargets, threshold);
              nextEnd = Math.max(cur.origStart + 0.15, sn.t);
              guide = sn.target;
            }
            setSnapGuideSec(guide);
            setDragPreview({
              kind: 'cue',
              cueId: cur.cueId,
              start_sec: cur.origStart,
              end_sec: round3(nextEnd),
            });
          }
        }
      };

      const onPointerMove = (ev: PointerEvent) => {
        latestEvent = ev;
        if (dragRafRef.current !== null) return;
        dragRafRef.current = requestAnimationFrame(() => {
          dragRafRef.current = null;
          if (latestEvent) applyMove(latestEvent);
        });
      };

      const detachListeners = () => {
        window.removeEventListener('pointermove', onPointerMove, true);
        window.removeEventListener('pointerup', finish, true);
        window.removeEventListener('pointercancel', finish, true);
        if (dragRafRef.current !== null) {
          cancelAnimationFrame(dragRafRef.current);
          dragRafRef.current = null;
        }
      };

      const finish = (ev: PointerEvent) => {
        detachListeners();
        dragCleanupRef.current = null;
        const cur = dragSessionRef.current;
        const preview = dragPreviewRef.current;
        dragSessionRef.current = null;
        setDragPreview(null);
        setSnapGuideSec(null);

        if (!cur) return;
        if (cur.kind === 'scrub') {
          playback.seek(Math.min(clientXToSec(ev.clientX), Math.max(0, layout.total_duration_sec)));
          return;
        }
        if (!preview) return;

        if (preview.kind === 'video-trim') {
          const trimIsImage =
            (cur.kind === 'video-trim-in' || cur.kind === 'video-trim-out') && Boolean(cur.isImage);
          runAction((s) => ({
            spec: updateVideoClip(s, preview.clipId, {
              ...(trimIsImage ? { media_type: 'image' as const } : {}),
              in_sec: preview.in_sec,
              out_sec: preview.out_sec,
            }),
            select: { kind: 'video', id: preview.clipId },
          }));
        } else if (preview.kind === 'video-reorder') {
          const toIdx =
            preview.insertIndex > preview.fromIndex ? preview.insertIndex - 1 : preview.insertIndex;
          if (toIdx !== preview.fromIndex) {
            runAction((s) => ({
              spec: reorderVideo(s, preview.fromIndex, toIdx),
              select: { kind: 'video', id: preview.clipId },
            }));
          }
        } else if (preview.kind === 'audio') {
          runAction((s) => {
            if (preview.track === 'voice') {
              const target = s.voice_clips.find((c) => c.clip_id === preview.clipId);
              if (!target) return { spec: s };
              const moved = moveItemStart(target, layout, preview.start_sec);
              return {
                spec: updateAudioClip(s, 'voice', preview.clipId, {
                  start_sec: moved.start_sec,
                  anchor_clip_id: moved.anchor_clip_id,
                  anchor_offset_sec: moved.anchor_offset_sec,
                  in_sec: preview.in_sec,
                  out_sec: preview.out_sec,
                }),
                select: { kind: 'voice', id: preview.clipId },
              };
            }
            const target = s.sfx_clips.find((c) => c.clip_id === preview.clipId);
            if (!target) return { spec: s };
            const moved = moveItemStart(target, layout, preview.start_sec);
            return {
              spec: updateAudioClip(s, 'sfx', preview.clipId, {
                start_sec: moved.start_sec,
                anchor_clip_id: moved.anchor_clip_id,
                anchor_offset_sec: moved.anchor_offset_sec,
                in_sec: preview.in_sec,
                out_sec: preview.out_sec,
                lane: preview.lane,
              }),
              select: { kind: 'sfx', id: preview.clipId },
            };
          });
        } else if (preview.kind === 'cue') {
          runAction((s) => {
            const target = s.subtitle?.cues.find((c) => c.id === preview.cueId);
            if (!target) return { spec: s };
            const moved =
              Math.abs(preview.start_sec - target.start_sec) > 0.0005
                ? moveItemStart(target, layout, preview.start_sec)
                : target;
            return {
              spec: updateCue(s, preview.cueId, {
                start_sec: preview.start_sec,
                end_sec: preview.end_sec,
                anchor_clip_id: moved.anchor_clip_id,
                anchor_offset_sec: moved.anchor_offset_sec,
              }),
              select: { kind: 'cue', id: preview.cueId },
            };
          });
        }
      };

      dragCleanupRef.current = () => {
        detachListeners();
        dragSessionRef.current = null;
      };
      window.addEventListener('pointermove', onPointerMove, true);
      window.addEventListener('pointerup', finish, true);
      window.addEventListener('pointercancel', finish, true);
    },
    [clientXToSec, layout, playback, runAction, spec.sfx_clips, spec.voice_clips],
  );

  /* -------------------------- HTML5 Drag & Drop from MediaBin -------------------------- */

  const handleTrackDragOver = (e: ReactDragEvent, track: TimelineTrackId) => {
    if (!e.dataTransfer.types.includes(TIMELINE_DND_MIME)) return;
    e.preventDefault();
    e.dataTransfer.dropEffect = 'copy';
    let lane: number | undefined;
    let insertIndex: number | undefined;
    if (track === 'A2' && a2TrackRef.current) {
      const r = a2TrackRef.current.getBoundingClientRect();
      lane = clamp(Math.floor((e.clientY - r.top) / SFX_LANE_H), 0, TIMELINE_LIMITS.SFX_LANES - 1);
    } else if (track === 'V1') {
      const at = clientXToSec(e.clientX);
      insertIndex = layout.clips.length;
      for (let i = 0; i < layout.clips.length; i += 1) {
        const mid = (layout.clips[i].start_sec + layout.clips[i].end_sec) / 2;
        if (at < mid) {
          insertIndex = i;
          break;
        }
      }
    }
    setDropHover((prev) =>
      prev?.track === track && prev.lane === lane && prev.insertIndex === insertIndex
        ? prev
        : { track, lane, insertIndex },
    );
  };

  const handleTrackDrop = (e: ReactDragEvent, track: TimelineTrackId) => {
    setDropHover(null);
    const raw = e.dataTransfer.getData(TIMELINE_DND_MIME);
    if (!raw) return;
    e.preventDefault();
    let payload: StudioDragPayload;
    try {
      payload = JSON.parse(raw) as StudioDragPayload;
    } catch {
      return;
    }
    let at = clientXToSec(e.clientX);
    if (snapEnabled) {
      const targets = collectSnapTargets(spec, layout, playback.getTime(), markers);
      at = snapTime(at, targets, 7 / pps).t;
    }
    let lane: number | undefined;
    let insertIndex: number | undefined;
    if (track === 'A2' && a2TrackRef.current) {
      const r = a2TrackRef.current.getBoundingClientRect();
      lane = clamp(Math.floor((e.clientY - r.top) / SFX_LANE_H), 0, TIMELINE_LIMITS.SFX_LANES - 1);
    } else if (track === 'V1') {
      insertIndex = layout.clips.length;
      for (let i = 0; i < layout.clips.length; i += 1) {
        const mid = (layout.clips[i].start_sec + layout.clips[i].end_sec) / 2;
        if (at < mid) {
          insertIndex = i;
          break;
        }
      }
    }
    runAction(
      buildDropAction(payload, at, { resolveMedia, textNodes }, { track, lane, insertIndex }),
    );
  };

  /* -------------------------- Transition Popover -------------------------- */

  useEscapeLayer(
    Boolean(transitionMenu),
    () => {
      setTransitionMenu(null);
      return true;
    },
    LAYERS.CONTEXT_PORTAL,
  );

  useEffect(() => {
    if (!transitionMenu) return;
    const onDown = (e: PointerEvent) => {
      const target = e.target as Node | null;
      if (target && !transitionPopRef.current?.contains(target)) {
        setTransitionMenu(null);
      }
    };
    window.addEventListener('pointerdown', onDown, true);
    return () => window.removeEventListener('pointerdown', onDown, true);
  }, [transitionMenu]);

  /* -------------------------- Derived track geometry & summaries -------------------------- */

  const spanSec = useMemo(() => {
    let maxEnd = Math.max(8, layout.total_duration_sec + 2);
    for (const c of spec.voice_clips) maxEnd = Math.max(maxEnd, c.start_sec + audioClipDuration(c) + 1);
    for (const c of spec.sfx_clips) maxEnd = Math.max(maxEnd, c.start_sec + audioClipDuration(c) + 1);
    for (const c of spec.subtitle?.cues ?? []) maxEnd = Math.max(maxEnd, c.end_sec + 1);
    return maxEnd;
  }, [layout.total_duration_sec, spec.sfx_clips, spec.subtitle?.cues, spec.voice_clips]);

  const timelinePxWidth = Math.max(520, Math.ceil(spanSec * pps) + 96);

  const rulerTicks = useMemo(() => {
    const { major, minor } = pickRulerIntervals(pps);
    const list: { sec: number; isMajor: boolean; label: string }[] = [];
    const steps = Math.min(2400, Math.ceil(spanSec / minor));
    const majorRatio = Math.max(1, Math.round(major / minor));
    for (let i = 0; i <= steps; i += 1) {
      const sec = round3(i * minor);
      const isMajor = i % majorRatio === 0;
      list.push({
        sec,
        isMajor,
        label: isMajor ? formatTimecode(sec, major < 1) : '',
      });
    }
    return list;
  }, [pps, spanSec]);

  const { offlineKeys, updatedKeys } = useMemo(() => {
    const off: string[] = [];
    const upd: string[] = [];
    for (const [k, st] of Object.entries(mediaStatus)) {
      if (st === 'offline') off.push(k);
      else if (st === 'updated') upd.push(k);
    }
    return { offlineKeys: off, updatedKeys: upd };
  }, [mediaStatus]);

  const clipOrderLabelById = useMemo(() => {
    const out: Record<string, string> = {};
    spec.video_clips.forEach((c, idx) => {
      out[c.clip_id] = `#${String(idx + 1).padStart(2, '0')}`;
    });
    return out;
  }, [spec.video_clips]);

  // Highlight the V1 clip that the currently selected voice/sfx/cue item is anchored to
  const highlightedAnchorClipId = useMemo(() => {
    if (!selection) return null;
    if (selection.kind === 'voice') {
      return spec.voice_clips.find((c) => c.clip_id === selection.id)?.anchor_clip_id ?? null;
    }
    if (selection.kind === 'sfx') {
      return spec.sfx_clips.find((c) => c.clip_id === selection.id)?.anchor_clip_id ?? null;
    }
    if (selection.kind === 'cue') {
      return spec.subtitle?.cues.find((c) => c.id === selection.id)?.anchor_clip_id ?? null;
    }
    return null;
  }, [selection, spec.sfx_clips, spec.subtitle?.cues, spec.voice_clips]);

  const videoMarkers = useMemo(() => markers.filter((m) => m.role === 'video'), [markers]);
  const voiceMarkers = useMemo(() => markers.filter((m) => m.role === 'voice'), [markers]);
  const bgmBeatMarkers = useMemo(() => markers.filter((m) => m.role === 'bgm' && m.kind === 'beat'), [markers]);

  const a2LaneCount =
    dropHover?.track === 'A2' || (dragPreview?.kind === 'audio' && dragPreview.track === 'sfx')
      ? TIMELINE_LIMITS.SFX_LANES
      : Math.max(
          1,
          Math.min(
            TIMELINE_LIMITS.SFX_LANES,
            spec.sfx_clips.reduce((m, c) => Math.max(m, (c.lane ?? 0) + 1), 1),
          ),
        );
  const a2TrackHeight = a2LaneCount === 1 ? SFX_SINGLE_ROW_H : a2LaneCount * SFX_LANE_H;

  /* -------------------------- Track Renderers -------------------------- */

  const renderMixButtons = (trackId: 'V1' | 'A1' | 'A2' | 'A3') => {
    const mix = trackMix[trackId];
    return (
      <div className="flex items-center gap-0.5">
        <button
          type="button"
          onClick={() => toggleTrackMute(trackId)}
          title={mix.muted ? '取消静音此轨' : '静音此轨 (Mute)'}
          className={`flex h-5 w-5 items-center justify-center rounded-[5px] border text-[10px] font-bold transition-colors cursor-pointer ${
            mix.muted
              ? 'border-danger/45 bg-danger/20 text-danger'
              : 'border-line bg-control/60 text-fg-faint hover:text-fg'
          }`}
        >
          M
        </button>
        <button
          type="button"
          onClick={() => toggleTrackSolo(trackId)}
          title={mix.solo ? '取消独奏此轨' : '独奏此轨 (Solo)'}
          className={`flex h-5 w-5 items-center justify-center rounded-[5px] border text-[10px] font-bold transition-colors cursor-pointer ${
            mix.solo
              ? 'border-warn/50 bg-warn/20 text-warn'
              : 'border-line bg-control/60 text-fg-faint hover:text-fg'
          }`}
        >
          S
        </button>
      </div>
    );
  };

  const renderVideoClip = (clip: TimelineVideoClip, idx: number) => {
    const baseLay = layout.by_id[clip.clip_id];
    if (!baseLay) return null;
    const isTrimming = dragPreview?.kind === 'video-trim' && dragPreview.clipId === clip.clip_id;
    const effIn = isTrimming ? dragPreview.in_sec : clip.in_sec;
    const effOut = isTrimming ? dragPreview.out_sec : clip.out_sec;
    const playDur = Math.max(0, (effOut - effIn) / (clip.speed || 1));
    const effDur = Math.max(TIMELINE_LIMITS.MIN_CLIP_SEC, playDur + Math.max(0, clip.hold_sec || 0));
    const leftPx = baseLay.start_sec * pps;
    const widthPx = Math.max(22, effDur * pps);
    const holdRatio = clip.hold_sec > 0 && effDur > 0 ? clamp(clip.hold_sec / effDur, 0, 0.92) : 0;

    const info = resolveMedia(clip.node_id);
    const isImage = clip.media_type === 'image' || info?.modality === 'image';
    const motionLabel = isImage
      ? (IMAGE_MOTION_OPTIONS.find((m) => m.value === (clip.motion ?? 'ken_burns_in'))?.label ?? '缓推')
      : null;
    const poster = info?.posterUrl || '';
    const status = mediaStatus[clip.clip_id] ?? 'ok';
    const isSelected = selection?.kind === 'video' && selection.id === clip.clip_id;
    const isAnchorTarget = highlightedAnchorClipId === clip.clip_id;
    const isReordering = dragPreview?.kind === 'video-reorder' && dragPreview.clipId === clip.clip_id;

    return (
      <div
        key={clip.clip_id}
        style={{ left: leftPx, width: widthPx }}
        onClick={(e) => {
          e.stopPropagation();
          setSelection({ kind: 'video', id: clip.clip_id });
        }}
        onDoubleClick={(e) => {
          e.stopPropagation();
          playback.seek(baseLay.start_sec);
        }}
        onPointerDown={(e) => {
          if (e.button !== 0) return;
          e.stopPropagation();
          setSelection({ kind: 'video', id: clip.clip_id });
          startDragSession({
            kind: 'video-reorder',
            clipId: clip.clip_id,
            fromIndex: idx,
            startX: e.clientX,
            moved: false,
          });
        }}
        className={`group/vclip absolute top-1 bottom-1 overflow-hidden rounded-[8px] border select-none transition-shadow cursor-grab active:cursor-grabbing ${
          status === 'offline'
            ? 'border-danger bg-danger/15'
            : isSelected
              ? 'z-[6] border-accent ring-2 ring-accent/45 shadow-lm-md'
              : isAnchorTarget
                ? 'z-[5] border-accent/70 ring-1 ring-accent/35'
                : 'border-white/18 bg-[#12141a] hover:border-white/35'
        } ${isReordering ? 'opacity-55' : ''}`}
      >
        {/* Poster-tiled background (zero per-frame video decode) */}
        <div
          style={
            poster
              ? {
                  backgroundImage: `url("${poster}")`,
                  backgroundRepeat: 'repeat-x',
                  backgroundSize: 'auto 100%',
                  backgroundPosition: 'left center',
                }
              : undefined
          }
          className={`absolute inset-0 ${
            poster
              ? 'opacity-72'
              : 'bg-[linear-gradient(135deg,#171a22_0%,#222634_50%,#171a22_100%)]'
          } ${!isImage && clip.muted ? 'grayscale-[45%]' : ''}`}
        />
        <div className="pointer-events-none absolute inset-0 bg-gradient-to-b from-black/65 via-black/15 to-black/65" />

        {/* Freeze-frame hold_sec diagonal hatched tail */}
        {holdRatio > 0.01 && (
          <div
            style={{
              width: `${(holdRatio * 100).toFixed(2)}%`,
              backgroundImage:
                'repeating-linear-gradient(135deg, rgba(250,204,21,0.28) 0px, rgba(250,204,21,0.28) 5px, rgba(0,0,0,0.52) 5px, rgba(0,0,0,0.52) 10px)',
            }}
            title={`尾帧定格 ${formatSec(clip.hold_sec)}`}
            className="pointer-events-none absolute inset-y-0 right-0 flex items-end justify-end border-l border-amber-300/50 px-1.5 pb-1"
          >
            {clip.hold_sec * pps >= 38 && (
              <span className="rounded-[4px] bg-black/75 px-1 py-0.5 text-[9px] font-medium text-amber-200 tabular-nums">
                定格 {formatSec(clip.hold_sec)}
              </span>
            )}
          </div>
        )}

        {/* Top label & status badges */}
        <div className="pointer-events-none relative z-[2] flex items-center gap-1 px-2 pt-1">
          <span className="rounded-[4px] bg-black/70 px-1 py-0.5 font-mono text-[10px] font-semibold text-white/90 tabular-nums">
            #{String(idx + 1).padStart(2, '0')}
          </span>
          <span className="truncate text-[11px] font-medium text-white drop-shadow">
            {clip.title || info?.title || `镜头 ${idx + 1}`}
          </span>
          <div className="flex-1" />
          {status === 'offline' && (
            <span className="inline-flex shrink-0 items-center gap-0.5 rounded-[4px] bg-danger px-1.5 py-0.5 text-[10px] font-semibold text-white">
              <AlertTriangle className="h-2.5 w-2.5" />
              素材离线
            </span>
          )}
          {status === 'updated' && (
            <span className="inline-flex shrink-0 items-center rounded-[4px] bg-amber-400 px-1.5 py-0.5 text-[10px] font-semibold text-black">
              素材已更新
            </span>
          )}
        </div>

        {/* Bottom meta badges */}
        <div className="pointer-events-none absolute right-2 bottom-1 left-2 z-[2] flex items-center gap-1 text-[10px] text-white/80 tabular-nums">
          <span>{formatSec(effDur)}</span>
          {isImage && motionLabel && (
            <span className="rounded-[4px] bg-black/70 px-1 py-0.2 text-[9px] font-medium text-white/90">
              图 · {motionLabel}
            </span>
          )}
          {!isImage && Math.abs((clip.speed || 1) - 1) > 0.01 && (
            <span className="rounded-[4px] bg-accent/85 px-1 py-0.2 font-semibold text-white">
              {round2(clip.speed)}x
            </span>
          )}
          {!isImage && clip.muted && (
            <span className="inline-flex items-center rounded-[4px] bg-black/70 px-1 py-0.5 text-white/75">
              <VolumeX className="h-2.5 w-2.5" />
            </span>
          )}
        </div>

        {/* Left & Right trim handles */}
        {!isImage && (
          <div
            title="拖动裁切入点 (in_sec)"
            onPointerDown={(e) => {
              if (e.button !== 0) return;
              e.stopPropagation();
              setSelection({ kind: 'video', id: clip.clip_id });
              startDragSession({
                kind: 'video-trim-in',
                clipId: clip.clip_id,
                isImage: false,
                startX: e.clientX,
                origIn: clip.in_sec,
                origOut: clip.out_sec,
                speed: clip.speed || 1,
                sourceDuration: clip.source_duration_sec ?? info?.durationSec ?? null,
                origStartSec: baseLay.start_sec,
                origEndSec: baseLay.end_sec,
                snapTargets: collectSnapTargets(
                  spec,
                  layout,
                  playback.getTime(),
                  markers,
                  new Set([clip.clip_id]),
                ),
              });
            }}
            className="absolute inset-y-0 left-0 z-[4] flex w-2.5 cursor-ew-resize items-center justify-center bg-black/25 opacity-0 transition-opacity group-hover/vclip:opacity-100 hover:!bg-accent/80"
          >
            <span className="h-4 w-0.5 rounded-full bg-white/90" />
          </div>
        )}
        <div
          title={isImage ? '拖动调整图片停留时长 (0.4s ~ 30s)' : '拖动裁切出点 (out_sec)'}
          onPointerDown={(e) => {
            if (e.button !== 0) return;
            e.stopPropagation();
            setSelection({ kind: 'video', id: clip.clip_id });
            startDragSession({
              kind: 'video-trim-out',
              clipId: clip.clip_id,
              isImage,
              startX: e.clientX,
              origIn: isImage ? 0 : clip.in_sec,
              origOut: clip.out_sec,
              speed: isImage ? 1 : clip.speed || 1,
              sourceDuration: isImage ? null : (clip.source_duration_sec ?? info?.durationSec ?? null),
              origStartSec: baseLay.start_sec,
              origEndSec: baseLay.end_sec,
              snapTargets: collectSnapTargets(
                spec,
                layout,
                playback.getTime(),
                markers,
                new Set([clip.clip_id]),
              ),
            });
          }}
          className="absolute inset-y-0 right-0 z-[4] flex w-2.5 cursor-ew-resize items-center justify-center bg-black/25 opacity-0 transition-opacity group-hover/vclip:opacity-100 hover:!bg-accent/80"
        >
          <span className="h-4 w-0.5 rounded-full bg-white/90" />
        </div>
      </div>
    );
  };

  const renderTransitionPill = (clip: TimelineVideoClip, idx: number) => {
    if (idx === 0) return null;
    const lay = layout.by_id[clip.clip_id];
    if (!lay) return null;
    const trType = clip.transition_in?.type ?? 'none';
    const centerSec = isXfade(lay.transition_type)
      ? lay.start_sec + lay.transition_sec / 2
      : lay.start_sec;
    const x = centerSec * pps;
    const opt = TRANSITION_OPTIONS.find((o) => o.value === trType);
    const active = trType !== 'none';
    const isMenuOpen = transitionMenu?.clipId === clip.clip_id;

    return (
      <button
        key={`tr:${clip.clip_id}`}
        type="button"
        style={{ left: x }}
        onPointerDown={(e) => e.stopPropagation()}
        onClick={(e) => {
          e.stopPropagation();
          const r = e.currentTarget.getBoundingClientRect();
          setTransitionMenu((prev) =>
            prev?.clipId === clip.clip_id
              ? null
              : {
                  clipId: clip.clip_id,
                  anchorRect: { top: r.top, left: r.left, bottom: r.bottom, width: r.width },
                },
          );
        }}
        title={`切镜转场：${opt?.label ?? '硬切'}${active && lay.transition_sec > 0 ? ` (${round2(lay.transition_sec)}s)` : ''} · 点击修改`}
        className={`absolute top-1/2 z-[8] flex -translate-x-1/2 -translate-y-1/2 items-center gap-1 rounded-full border px-1.5 py-0.5 text-[10px] font-medium shadow-lm-sm transition-all cursor-pointer ${
          active || isMenuOpen
            ? 'border-accent bg-elevated text-accent ring-1 ring-accent/35'
            : 'border-white/25 bg-black/75 text-white/75 opacity-80 hover:border-accent/60 hover:text-white hover:opacity-100'
        }`}
      >
        <ArrowRightLeft className="h-2.5 w-2.5 shrink-0" />
        {active && (
          <span className="whitespace-nowrap tabular-nums">
            {opt?.label}
            {isXfade(trType) && clip.transition_in.duration_sec > 0
              ? ` ${round2(clip.transition_in.duration_sec)}s`
              : ''}
          </span>
        )}
      </button>
    );
  };

  const renderAudioClipItem = (
    clip: TimelineVoiceClip | TimelineSfxClip,
    kind: 'voice' | 'sfx',
  ) => {
    const isPreview =
      dragPreview?.kind === 'audio' &&
      dragPreview.track === kind &&
      dragPreview.clipId === clip.clip_id;
    const startSec = isPreview ? dragPreview.start_sec : clip.start_sec;
    const inSec = isPreview ? dragPreview.in_sec : clip.in_sec;
    const outSec = isPreview ? dragPreview.out_sec : clip.out_sec;
    const lane =
      kind === 'sfx'
        ? isPreview
          ? dragPreview.lane
          : clamp((clip as TimelineSfxClip).lane, 0, TIMELINE_LIMITS.SFX_LANES - 1)
        : 0;
    const dur = Math.max(TIMELINE_LIMITS.MIN_SOURCE_SPAN, outSec - inSec);
    const leftPx = startSec * pps;
    const widthPx = Math.max(18, dur * pps);

    const nodeId = clip.node_id;
    const info = nodeId ? resolveMedia(nodeId) : null;
    const anchors = nodeId ? anchorsByNode[nodeId] : undefined;
    const status = mediaStatus[clip.clip_id] ?? 'ok';
    const isSelected = selection?.kind === kind && selection.id === clip.clip_id;
    const anchorShotLabel = clip.anchor_clip_id ? clipOrderLabelById[clip.anchor_clip_id] : null;
    const waveColor = kind === 'voice' ? '#34d399' : '#fbbf24';

    return (
      <div
        key={clip.clip_id}
        style={{
          left: leftPx,
          width: widthPx,
          ...(kind === 'sfx'
            ? a2LaneCount === 1 && lane === 0
              ? { top: 2, height: SFX_SINGLE_ROW_H - 4 }
              : { top: lane * SFX_LANE_H + 2, height: SFX_LANE_H - 4 }
            : { top: 3, bottom: 3 }),
        }}
        onClick={(e) => {
          e.stopPropagation();
          setSelection({ kind, id: clip.clip_id });
        }}
        onPointerDown={(e) => {
          if (e.button !== 0) return;
          e.stopPropagation();
          setSelection({ kind, id: clip.clip_id });
          startDragSession({
            kind: 'audio-move',
            track: kind,
            clipId: clip.clip_id,
            startX: e.clientX,
            startY: e.clientY,
            origStart: clip.start_sec,
            duration: audioClipDuration(clip),
            origLane: kind === 'sfx' ? (clip as TimelineSfxClip).lane : 0,
            moved: false,
            snapTargets: collectSnapTargets(
              spec,
              layout,
              playback.getTime(),
              markers,
              new Set([clip.clip_id]),
            ),
          });
        }}
        className={`group/aclip absolute overflow-hidden rounded-[6px] border select-none cursor-grab active:cursor-grabbing ${
          status === 'offline'
            ? 'border-danger bg-danger/15'
            : isSelected
              ? 'z-[6] border-accent ring-2 ring-accent/45 shadow-lm-sm'
              : kind === 'voice'
                ? 'border-emerald-500/35 bg-emerald-950/55 hover:border-emerald-400/65'
                : 'border-amber-500/35 bg-amber-950/55 hover:border-amber-400/65'
        }`}
      >
        <WaveformCanvas
          peaks={anchors?.waveform_peaks}
          peaksPerSec={anchors?.peaks_per_sec}
          inSec={inSec}
          displayDurationSec={dur}
          sourceDurationSec={
            clip.source_duration_sec ?? info?.durationSec ?? anchors?.duration_sec ?? null
          }
          fadeInSec={clip.fade_in_sec}
          fadeOutSec={clip.fade_out_sec}
          color={waveColor}
          seedKey={
            kind === 'sfx' && (clip as TimelineSfxClip).sfx_id
              ? (clip as TimelineSfxClip).sfx_id!
              : clip.clip_id
          }
          muted={clip.muted}
        />

        <div className="pointer-events-none relative z-[2] flex h-full items-center gap-1 px-1.5 text-[10px]">
          {clip.anchor_clip_id && (
            <span
              title={`已锚定到镜头 ${anchorShotLabel ?? clip.anchor_clip_id}（偏移 ${clip.anchor_offset_sec >= 0 ? '+' : ''}${round2(clip.anchor_offset_sec)}s）`}
              className="inline-flex shrink-0 items-center gap-0.5 rounded-[3px] bg-black/55 px-1 py-0.2 text-[9px] text-white/90"
            >
              <Link2 className="h-2.5 w-2.5 text-accent" />
              {anchorShotLabel && widthPx >= 76 ? <span>{anchorShotLabel}</span> : null}
            </span>
          )}
          <span className="min-w-0 truncate rounded bg-black/50 px-1.5 py-0.5 font-medium text-white shadow-xs">
            {clip.title || (kind === 'voice' ? '配音' : '音效')}
          </span>
          <div className="flex-1" />
          {clip.muted && <VolumeX className="h-2.5 w-2.5 shrink-0 text-white/75" />}
          {status === 'offline' && (
            <span className="shrink-0 rounded-[3px] bg-danger px-1 text-[9px] font-semibold text-white">
              离线
            </span>
          )}
          {status === 'updated' && (
            <span className="shrink-0 rounded-[3px] bg-amber-400 px-1 text-[9px] font-semibold text-black">
              已更新
            </span>
          )}
        </div>

        {/* Trim handles */}
        <div
          title="拖动裁切音频起点"
          onPointerDown={(e) => {
            if (e.button !== 0) return;
            e.stopPropagation();
            setSelection({ kind, id: clip.clip_id });
            startDragSession({
              kind: 'audio-trim-in',
              track: kind,
              clipId: clip.clip_id,
              startX: e.clientX,
              origStart: clip.start_sec,
              origIn: clip.in_sec,
              origOut: clip.out_sec,
              sourceDuration: clip.source_duration_sec ?? info?.durationSec ?? null,
              snapTargets: collectSnapTargets(
                spec,
                layout,
                playback.getTime(),
                markers,
                new Set([clip.clip_id]),
              ),
            });
          }}
          className="absolute inset-y-0 left-0 z-[4] w-2 cursor-ew-resize bg-white/0 opacity-0 transition-opacity group-hover/aclip:opacity-100 hover:!bg-accent/80"
        />
        <div
          title="拖动裁切音频终点"
          onPointerDown={(e) => {
            if (e.button !== 0) return;
            e.stopPropagation();
            setSelection({ kind, id: clip.clip_id });
            startDragSession({
              kind: 'audio-trim-out',
              track: kind,
              clipId: clip.clip_id,
              startX: e.clientX,
              origStart: clip.start_sec,
              origIn: clip.in_sec,
              origOut: clip.out_sec,
              sourceDuration: clip.source_duration_sec ?? info?.durationSec ?? null,
              snapTargets: collectSnapTargets(
                spec,
                layout,
                playback.getTime(),
                markers,
                new Set([clip.clip_id]),
              ),
            });
          }}
          className="absolute inset-y-0 right-0 z-[4] w-2 cursor-ew-resize bg-white/0 opacity-0 transition-opacity group-hover/aclip:opacity-100 hover:!bg-accent/80"
        />
      </div>
    );
  };

  const renderSubtitleCue = (cue: TimelineSubtitleCue) => {
    const isPreview = dragPreview?.kind === 'cue' && dragPreview.cueId === cue.id;
    const s = isPreview ? dragPreview.start_sec : cue.start_sec;
    const e = isPreview ? dragPreview.end_sec : cue.end_sec;
    const dur = Math.max(0.1, e - s);
    const leftPx = s * pps;
    const widthPx = Math.max(20, dur * pps);
    const isSelected = selection?.kind === 'cue' && selection.id === cue.id;
    const subDisabled = spec.subtitle?.enabled === false;
    const anchorShotLabel = cue.anchor_clip_id ? clipOrderLabelById[cue.anchor_clip_id] : null;

    return (
      <div
        key={cue.id}
        style={{ left: leftPx, width: widthPx }}
        onClick={(ev) => {
          ev.stopPropagation();
          setSelection({ kind: 'cue', id: cue.id });
        }}
        onPointerDown={(ev) => {
          if (ev.button !== 0) return;
          ev.stopPropagation();
          setSelection({ kind: 'cue', id: cue.id });
          startDragSession({
            kind: 'cue-move',
            cueId: cue.id,
            startX: ev.clientX,
            origStart: cue.start_sec,
            origEnd: cue.end_sec,
            moved: false,
            snapTargets: collectSnapTargets(
              spec,
              layout,
              playback.getTime(),
              markers,
              new Set([cue.id]),
            ),
          });
        }}
        className={`group/cue absolute top-1 bottom-1 flex items-center gap-1 overflow-hidden rounded-[6px] border px-1.5 text-[11px] select-none cursor-grab active:cursor-grabbing ${
          isSelected
            ? 'z-[6] border-accent bg-violet-950/80 text-white ring-2 ring-accent/45'
            : 'border-violet-400/35 bg-violet-950/55 text-violet-100 hover:border-violet-300/65'
        } ${subDisabled ? 'opacity-45' : ''}`}
      >
        {cue.anchor_clip_id && (
          <span
            title={`锚定到镜头 ${anchorShotLabel ?? cue.anchor_clip_id}`}
            className="inline-flex shrink-0 items-center text-accent"
          >
            <Link2 className="h-2.5 w-2.5" />
          </span>
        )}
        <span
          title={cue.text ? cue.text.replace(/\*\*([^*\r\n]{1,200}?)\*\*/g, '$1') : undefined}
          className="truncate"
        >
          {cue.text
            ? renderSubtitleWithHighlights(
                cue.text,
                spec.subtitle?.style_preset ?? 'cinema_clean',
                '#FCD34D',
              )
            : '（空字幕）'}
        </span>

        <div
          title="拖动调整字幕入点"
          onPointerDown={(ev) => {
            if (ev.button !== 0) return;
            ev.stopPropagation();
            setSelection({ kind: 'cue', id: cue.id });
            startDragSession({
              kind: 'cue-trim-in',
              cueId: cue.id,
              startX: ev.clientX,
              origStart: cue.start_sec,
              origEnd: cue.end_sec,
              moved: true,
              snapTargets: collectSnapTargets(
                spec,
                layout,
                playback.getTime(),
                markers,
                new Set([cue.id]),
              ),
            });
          }}
          className="absolute inset-y-0 left-0 z-[4] w-2 cursor-ew-resize opacity-0 group-hover/cue:opacity-100 hover:bg-accent/80"
        />
        <div
          title="拖动调整字幕出点"
          onPointerDown={(ev) => {
            if (ev.button !== 0) return;
            ev.stopPropagation();
            setSelection({ kind: 'cue', id: cue.id });
            startDragSession({
              kind: 'cue-trim-out',
              cueId: cue.id,
              startX: ev.clientX,
              origStart: cue.start_sec,
              origEnd: cue.end_sec,
              moved: true,
              snapTargets: collectSnapTargets(
                spec,
                layout,
                playback.getTime(),
                markers,
                new Set([cue.id]),
              ),
            });
          }}
          className="absolute inset-y-0 right-0 z-[4] w-2 cursor-ew-resize opacity-0 group-hover/cue:opacity-100 hover:bg-accent/80"
        />
      </div>
    );
  };

  const renderBgmBar = () => {
    const bgm = spec.bgm;
    if (!bgm || layout.total_duration_sec <= 0) return null;
    const bgmAnchors = bgm.node_id ? anchorsByNode[bgm.node_id] : undefined;
    const bgmInfo = bgm.node_id ? resolveMedia(bgm.node_id) : null;
    const srcDur =
      bgm.source_duration_sec ??
      bgmInfo?.durationSec ??
      (typeof bgmAnchors?.duration_sec === 'number' ? bgmAnchors.duration_sec : null);
    const total = layout.total_duration_sec;
    const displayDur =
      !bgm.loop && srcDur && srcDur > bgm.in_sec
        ? Math.min(total, Math.max(0.2, srcDur - bgm.in_sec))
        : total;
    const widthPx = Math.max(24, displayDur * pps);
    const status = mediaStatus.bgm ?? 'ok';
    const isSelected = selection?.kind === 'bgm';

    // Loop cycle wrap seam ticks
    const loopSeams: number[] = [];
    if (bgm.loop && srcDur && srcDur > 0.25) {
      let seam = Math.max(0, srcDur - bgm.in_sec);
      while (seam < displayDur - 0.05 && loopSeams.length < 120) {
        if (seam > 0.05) loopSeams.push(seam);
        seam += srcDur;
      }
    }

    return (
      <div
        style={{ left: 0, width: widthPx }}
        onClick={(e) => {
          e.stopPropagation();
          setSelection({ kind: 'bgm' });
        }}
        className={` absolute top-1 bottom-1 overflow-hidden rounded-[6px] border select-none cursor-pointer ${
          status === 'offline'
            ? 'border-danger bg-danger/15'
            : isSelected
              ? 'z-[6] border-accent ring-2 ring-accent/45'
              : 'border-sky-500/35 bg-sky-950/55 hover:border-sky-400/65'
        }`}
      >
        <WaveformCanvas
          peaks={bgmAnchors?.waveform_peaks}
          peaksPerSec={bgmAnchors?.peaks_per_sec}
          inSec={bgm.in_sec}
          displayDurationSec={displayDur}
          sourceDurationSec={srcDur}
          loop={bgm.loop}
          fadeInSec={bgm.fade_in_sec}
          fadeOutSec={bgm.fade_out_sec}
          color="#38bdf8"
          seedKey={bgm.sfx_id ?? bgm.node_id ?? 'bgm'}
          muted={bgm.muted}
        />

        {/* Loop wrap seam markers */}
        {loopSeams.map((sec) => (
          <div
            key={`seam:${sec}`}
            style={{ left: sec * pps }}
            title={`配乐循环接缝 (${formatSec(sec)})`}
            className="pointer-events-none absolute inset-y-0 z-[2] border-l border-dashed border-sky-300/45"
          />
        ))}

        {/* Beat anchor tick dots */}
        {bgmBeatMarkers.map((m, i) => (
          <div
            key={`beat:${i}:${m.t}`}
            style={{ left: m.t * pps }}
            title={`节拍锚点 ${formatSec(m.t)}`}
            className="pointer-events-none absolute bottom-0 z-[2] h-2 w-[1.5px] bg-rose-400/80"
          />
        ))}

        <div className="pointer-events-none relative z-[3] flex h-full items-center gap-1.5 px-2 text-[10px] text-white">
          <span className="inline-flex min-w-0 items-center gap-1 rounded bg-black/50 px-1.5 py-0.5 font-medium text-white shadow-xs">
            <Music className="h-3 w-3 shrink-0 text-sky-300" />
            <span className="truncate">{bgm.title || '背景配乐'}</span>
          </span>
          <span className="shrink-0 rounded bg-black/45 px-1 py-0.5 text-white/80 tabular-nums">
            {bgm.volume_db}dB
          </span>
          {bgm.ducking && (
            <span className="rounded-[3px] bg-black/50 px-1 py-0.2 text-[9px] text-sky-200">
              闪避
            </span>
          )}
          {bgm.loop && (
            <span className="rounded-[3px] bg-black/50 px-1 py-0.2 text-[9px] text-white/75">
              循环
            </span>
          )}
          {bgmAnchors?.estimated_bpm ? (
            <span className="rounded-[3px] bg-black/50 px-1 py-0.2 text-[9px] text-rose-200 tabular-nums">
              ~{Math.round(bgmAnchors.estimated_bpm)} BPM
            </span>
          ) : null}
          <div className="flex-1" />
          {bgm.muted && <VolumeX className="h-3 w-3 shrink-0 text-white/75" />}
          {status === 'offline' && (
            <span className="rounded-[3px] bg-danger px-1 text-[9px] font-semibold text-white">
              素材离线
            </span>
          )}
          {status === 'updated' && (
            <span className="rounded-[3px] bg-amber-400 px-1 text-[9px] font-semibold text-black">
              素材已更新
            </span>
          )}
        </div>
      </div>
    );
  };

  /* -------------------------- Transition Portal Content -------------------------- */

  const activeTransitionClip = transitionMenu
    ? spec.video_clips.find((c) => c.clip_id === transitionMenu.clipId) ?? null
    : null;

  const transitionPopoverNode =
    transitionMenu && activeTransitionClip && typeof document !== 'undefined'
      ? (() => {
          const popW = 264;
          const popEstH = 248;
          const left = clamp(
            Math.round(transitionMenu.anchorRect.left + transitionMenu.anchorRect.width / 2 - popW / 2),
            12,
            window.innerWidth - popW - 12,
          );
          const preferAbove = transitionMenu.anchorRect.top > popEstH + 24;
          const top = preferAbove
            ? Math.max(12, Math.round(transitionMenu.anchorRect.top - popEstH - 8))
            : Math.min(window.innerHeight - popEstH - 12, Math.round(transitionMenu.anchorRect.bottom + 8));
          const curType = activeTransitionClip.transition_in.type;
          const curDur =
            activeTransitionClip.transition_in.duration_sec > 0
              ? activeTransitionClip.transition_in.duration_sec
              : curType === 'fade_black'
                ? 0.25
                : 0.5;

          return createPortal(
            <div
              ref={transitionPopRef}
              style={{ left, top, width: popW, zIndex: LAYERS.CONTEXT_PORTAL }}
              onPointerDown={(e) => e.stopPropagation()}
              onClick={(e) => e.stopPropagation()}
              className="fixed rounded-[12px] border border-line-strong bg-elevated p-3 text-[12px] text-fg shadow-lm-lg select-none"
            >
              <div className="mb-2 flex items-center justify-between">
                <span className="font-semibold text-fg">切镜转场</span>
                <button
                  type="button"
                  onClick={() => {
                    runAction((s) => ({
                      spec: {
                        ...s,
                        video_clips: s.video_clips.map((c, i) =>
                          i === 0
                            ? c
                            : {
                                ...c,
                                transition_in: {
                                  type: curType,
                                  duration_sec: curType === 'none' ? 0 : curDur,
                                },
                              },
                        ),
                      },
                      message: '已将该转场应用到全部切点',
                    }));
                    setTransitionMenu(null);
                  }}
                  className="text-[11px] font-medium text-accent hover:underline cursor-pointer"
                >
                  应用到全部切点
                </button>
              </div>
              <div className="grid grid-cols-2 gap-1">
                {TRANSITION_OPTIONS.map((opt) => {
                  const sel = curType === opt.value;
                  return (
                    <button
                      key={opt.value}
                      type="button"
                      title={opt.hint}
                      onClick={() => {
                        runAction((s) => ({
                          spec: setTransition(
                            s,
                            activeTransitionClip.clip_id,
                            opt.value as TimelineTransitionType,
                            opt.value === 'none' ? 0 : curDur,
                          ),
                        }));
                      }}
                      className={`flex items-center rounded-[8px] border px-2 py-1.5 text-left transition-colors cursor-pointer ${
                        sel
                          ? 'border-accent/50 bg-accent-soft text-accent'
                          : 'border-line bg-control/60 text-fg-muted hover:border-line-strong hover:text-fg'
                      }`}
                    >
                      <span className="text-[12px] font-medium">{opt.label}</span>
                    </button>
                  );
                })}
              </div>

              {curType !== 'none' && (
                <div className="mt-2.5 border-t border-line pt-2">
                  <div className="mb-1 flex items-center justify-between text-[11px] text-fg-muted">
                    <span>转场时长</span>
                    <span className="font-mono text-fg tabular-nums">{round2(curDur)}s</span>
                  </div>
                  <Slider
                    min={0.1}
                    max={1.5}
                    step={0.05}
                    value={clamp(curDur, 0.1, 1.5)}
                    ariaLabel="转场时长"
                    onChange={(v) => {
                      runAction(
                        (s) => ({
                          spec: setTransition(s, activeTransitionClip.clip_id, curType, v),
                        }),
                        { coalesceKey: `tr:${activeTransitionClip.clip_id}` },
                      );
                    }}
                  />
                </div>
              )}
            </div>,
            document.body,
          );
        })()
      : null;

  const reorderInsertX = useMemo(() => {
    if (dragPreview?.kind === 'video-reorder') {
      const idx = dragPreview.insertIndex;
      if (idx <= 0) return 0;
      if (idx >= layout.clips.length) return (layout.clips[layout.clips.length - 1]?.end_sec ?? 0) * pps;
      return layout.clips[idx].start_sec * pps;
    }
    if (dropHover?.track === 'V1' && dropHover.insertIndex !== undefined) {
      const idx = dropHover.insertIndex;
      if (idx <= 0) return 0;
      if (idx >= layout.clips.length) return (layout.clips[layout.clips.length - 1]?.end_sec ?? 0) * pps;
      return layout.clips[idx].start_sec * pps;
    }
    return null;
  }, [dragPreview, dropHover, layout.clips, pps]);

  const subtitleEnabled = spec.subtitle?.enabled ?? true;

  return (
    <section className="flex min-h-0 flex-col overflow-hidden rounded-[12px] border border-line bg-panel select-none">
      {/* Track Tools Bar */}
      <div className="flex shrink-0 flex-wrap items-center justify-between gap-2 border-b border-line bg-panel px-2.5 py-1.5">
        <div className="flex flex-wrap items-center gap-1">
          <Button
            size="sm"
            variant="ghost"
            onClick={handleSplitAtPlayhead}
            disabled={spec.video_clips.length === 0}
            icon={<Scissors className="h-3.5 w-3.5" />}
            title="在播放头位置切分视频镜头 (S)"
            className="!h-6 !px-2 !text-[11px]"
          >
            切分 (S)
          </Button>
          <Button
            size="sm"
            variant="ghost"
            onClick={handleAddCueAtPlayhead}
            disabled={spec.video_clips.length === 0}
            icon={<Plus className="h-3.5 w-3.5" />}
            title="在播放头位置插入一条字幕"
            className="!h-6 !px-2 !text-[11px]"
          >
            加字幕
          </Button>
          <Button
            size="sm"
            variant="ghost"
            disabled={!selection}
            onClick={() => runAction((s) => removeSelected(s, selection))}
            icon={<Trash2 className="h-3.5 w-3.5" />}
            title="删除选中片段 (Delete / Backspace)"
            className="!h-6 !px-2 !text-[11px]"
          >
            删除
          </Button>

          {updatedKeys.length > 0 && (
            <button
              type="button"
              onClick={() =>
                runAction((s) => ({
                  spec: realignUpdatedRefs(s, resolveMedia),
                  message: `已将 ${updatedKeys.length} 处更新素材重新对齐到最新时长`,
                }))
              }
              title="源节点已生成新版本，点击刷新快照并按新时长钳制出点"
              className="inline-flex h-6 items-center gap-1 rounded-full border border-warn/40 bg-warn/12 px-2.5 text-[11px] font-medium text-warn hover:bg-warn/20 cursor-pointer"
            >
              <RefreshCw className="h-3 w-3" />
              <span>素材已更新 ({updatedKeys.length}) · 重新对齐</span>
            </button>
          )}

          {offlineKeys.length > 0 && (
            <button
              type="button"
              onClick={() =>
                runAction((s) => ({
                  spec: removeOfflineItems(s, new Set(offlineKeys)),
                  select: null,
                  message: '已移除离线素材片段',
                }))
              }
              title="一键移除画布上已删除或无媒体的离线片段"
              className="inline-flex h-6 items-center gap-1 rounded-full border border-danger/40 bg-danger/12 px-2.5 text-[11px] font-medium text-danger hover:bg-danger/20 cursor-pointer"
            >
              <AlertTriangle className="h-3 w-3" />
              <span>离线 ({offlineKeys.length}) · 一键移除</span>
            </button>
          )}
        </div>

        <div className="flex items-center gap-1.5">
          <Chip
            active={snapEnabled}
            onClick={() => setSnapEnabled((v) => !v)}
            title="四重磁吸：播放头 / 片段边界 / 节拍与动作锚点 / 0.1s 网格（按住 Alt 可临时跳过磁吸）"
            className="!h-6 !px-2.5 !text-[11px]"
          >
            <Magnet className="h-3 w-3" />
            <span>磁吸</span>
          </Chip>

          <span className="mx-0.5 h-3.5 w-px bg-line" />

          <IconButton
            size="xs"
            onClick={() => setPps((p) => clamp(Math.round(p / 1.25), PPS_MIN, PPS_MAX))}
            title="缩小时间轴 (-)"
            aria-label="缩小时间轴"
          >
            <ZoomOut className="h-3.5 w-3.5" />
          </IconButton>
          <div className="w-24">
            <Slider
              min={PPS_MIN}
              max={PPS_MAX}
              step={2}
              value={pps}
              onChange={setPps}
              ariaLabel="时间轴缩放"
            />
          </div>
          <IconButton
            size="xs"
            onClick={() => setPps((p) => clamp(Math.round(p * 1.25), PPS_MIN, PPS_MAX))}
            title="放大时间轴 (+ / Ctrl+滚轮)"
            aria-label="放大时间轴"
          >
            <ZoomIn className="h-3.5 w-3.5" />
          </IconButton>
          <button
            type="button"
            onClick={fitToViewport}
            title="缩放适配全片时长"
            className="inline-flex h-6 items-center gap-1 rounded-[6px] border border-line bg-control/65 px-2 text-[11px] font-medium text-fg-muted hover:border-line-strong hover:text-fg cursor-pointer"
          >
            <Maximize2 className="h-3 w-3" />
            <span>适配</span>
          </button>

          <span className="mx-0.5 h-3.5 w-px bg-line" />

          <Tooltip
            side="bottom"
            toggleOnClick
            maxWidthClass="max-w-[min(320px,calc(100vw-24px))]"
            label={
              <div className="space-y-1.5 px-0.5 py-0.5 text-[11px] font-normal">
                <div className="font-semibold text-fg">剪辑台快捷键</div>
                <div className="grid grid-cols-[auto_1fr] items-center gap-x-3 gap-y-1">
                  <span className="font-mono text-[10px] text-fg-muted">Space</span>
                  <span>播放 / 暂停</span>
                  <span className="font-mono text-[10px] text-fg-muted">J / K / L</span>
                  <span>倒退 / 暂停 / 快进</span>
                  <span className="font-mono text-[10px] text-fg-muted">← / →</span>
                  <span>微调 0.1s（Shift 1s）</span>
                  <span className="font-mono text-[10px] text-fg-muted">S</span>
                  <span>切分镜头</span>
                  <span className="font-mono text-[10px] text-fg-muted">M</span>
                  <span>静音片段</span>
                  <span className="font-mono text-[10px] text-fg-muted">Del</span>
                  <span>删除片段</span>
                  <span className="font-mono text-[10px] text-fg-muted">Ctrl+Z / Ctrl+Shift+Z</span>
                  <span>撤销 / 重做</span>
                  <span className="font-mono text-[10px] text-fg-muted">Ctrl+滚轮</span>
                  <span>缩放时间轴</span>
                </div>
              </div>
            }
          >
            <IconButton size="xs" aria-label="剪辑台快捷键" className="cursor-help">
              <Keyboard className="h-3.5 w-3.5" />
            </IconButton>
          </Tooltip>
        </div>
      </div>

      {/* Scrollable Multi-Track Viewport */}
      <div
        ref={scrollRef}
        onClick={() => setSelection(null)}
        className="relative min-h-0 flex-1 overflow-auto bg-[#0e1015] [color-scheme:dark]"
      >
        <div
          ref={tracksAreaRef}
          style={{ width: HEADER_W + timelinePxWidth }}
          className="relative min-h-full"
        >
          {/* Playhead vertical needle + draggable top cap */}
          <div
            ref={playheadRef}
            style={{ left: HEADER_W, zIndex: 30 }}
            className="pointer-events-none absolute inset-y-0 w-0 will-change-transform"
          >
            <div
              title="拖动播放头"
              onPointerDown={(e) => {
                if (e.button !== 0) return;
                e.stopPropagation();
                startDragSession({ kind: 'scrub' }, e.clientX);
              }}
              className="pointer-events-auto absolute top-0.5 -left-[6px] h-3.5 w-3 cursor-ew-resize rounded-t-[3px] rounded-b-[6px] bg-rose-500 shadow"
            />
            <div className="absolute top-3 bottom-0 -left-[0.75px] w-[1.5px] bg-rose-500 shadow-[0_0_6px_rgba(244,63,94,0.65)]" />
          </div>

          {/* Snap alignment guide line */}
          {snapGuideSec !== null && (
            <div
              style={{ left: HEADER_W + snapGuideSec * pps, zIndex: 28 }}
              className="pointer-events-none absolute inset-y-0 w-[1px] bg-amber-300 shadow-[0_0_6px_rgba(252,211,77,0.8)]"
            />
          )}

          {/* Row 0: Sticky Time Ruler */}
          <div
            style={{ height: RULER_H }}
            className="sticky top-0 z-20 flex border-b border-white/10 bg-[#141720]/95 backdrop-blur-sm"
          >
            <div
              style={{ width: HEADER_W }}
              className="sticky left-0 z-20 flex shrink-0 items-center justify-between border-r border-white/10 bg-[#141720] px-2.5 text-[10px] font-medium text-white/55 tabular-nums"
            >
              <span>轨道</span>
              <span>{formatSec(layout.total_duration_sec)}</span>
            </div>
            <div
              onPointerDown={(e) => {
                if (e.button !== 0) return;
                e.stopPropagation();
                startDragSession({ kind: 'scrub' }, e.clientX);
              }}
              className="relative flex-1 cursor-ew-resize"
            >
              {rulerTicks.map((tk) => (
                <div
                  key={tk.sec}
                  style={{ left: tk.sec * pps }}
                  className="pointer-events-none absolute bottom-0"
                >
                  <div
                    className={
                      tk.isMajor ? 'h-3 w-px bg-white/35' : 'h-1.5 w-px bg-white/15'
                    }
                  />
                  {tk.isMajor && (
                    <span className="absolute bottom-2.5 left-1 font-mono text-[10px] whitespace-nowrap text-white/55 tabular-nums">
                      {tk.label}
                    </span>
                  )}
                </div>
              ))}
              {layout.total_duration_sec > 0 && (
                <div
                  style={{ left: layout.total_duration_sec * pps }}
                  title={`成片终点 ${formatTimecode(layout.total_duration_sec)}`}
                  className="pointer-events-none absolute inset-y-0 border-l border-dashed border-white/30"
                />
              )}
            </div>
          </div>

          {/* Row 1: T1 Subtitle Track */}
          <div
            style={{ height: T1_H }}
            className="flex border-b border-white/8"
            onDragOver={(e) => handleTrackDragOver(e, 'T1')}
            onDragLeave={() => setDropHover((p) => (p?.track === 'T1' ? null : p))}
            onDrop={(e) => handleTrackDrop(e, 'T1')}
          >
            <div
              style={{ width: HEADER_W }}
              onClick={(e) => e.stopPropagation()}
              className="sticky left-0 z-10 flex shrink-0 items-center justify-between border-r border-white/10 bg-[#141720] px-2.5"
            >
              <div className="flex items-center gap-1.5 text-[11px] font-medium text-violet-200">
                <Captions className="h-3.5 w-3.5 text-violet-400" />
                <span>T1 字幕</span>
              </div>
              <div className="flex items-center gap-0.5">
                <button
                  type="button"
                  onClick={handleAddCueAtPlayhead}
                  disabled={spec.video_clips.length === 0}
                  title="在播放头添加字幕"
                  className="flex h-5 w-5 items-center justify-center rounded-[5px] border border-white/12 bg-white/5 text-white/65 hover:text-white disabled:opacity-35 cursor-pointer"
                >
                  <Plus className="h-3 w-3" />
                </button>
                <button
                  type="button"
                  onClick={() =>
                    runAction((s) => ({
                      spec: {
                        ...s,
                        subtitle: s.subtitle
                          ? { ...s.subtitle, enabled: !s.subtitle.enabled }
                          : {
                              enabled: false,
                              source_node_id: null,
                              style_preset: 'cinema_clean',
                              cues: [],
                            },
                      },
                    }))
                  }
                  title={subtitleEnabled ? '隐藏字幕轨（导出时不烧录）' : '启用字幕轨'}
                  className={`flex h-5 w-5 items-center justify-center rounded-[5px] border transition-colors cursor-pointer ${
                    subtitleEnabled
                      ? 'border-violet-400/40 bg-violet-500/20 text-violet-200'
                      : 'border-white/12 bg-white/5 text-white/40'
                  }`}
                >
                  {subtitleEnabled ? <Eye className="h-3 w-3" /> : <EyeOff className="h-3 w-3" />}
                </button>
              </div>
            </div>
            <div
              onDoubleClick={(e) => {
                if (spec.video_clips.length === 0) return;
                e.stopPropagation();
                const at = clientXToSec(e.clientX);
                runAction((s) => addCueAt(s, layout, at, '新字幕'));
              }}
              className={`relative flex-1 transition-colors ${
                dropHover?.track === 'T1' ? 'bg-violet-500/15 ring-1 ring-inset ring-violet-400/50' : ''
              }`}
            >
              {(spec.subtitle?.cues ?? []).map(renderSubtitleCue)}
              {(!spec.subtitle || spec.subtitle.cues.length === 0) && (
                <div className="pointer-events-none flex h-full items-center pl-3 text-[10px] text-white/25">
                  双击空白处添加字幕，或从左侧「字幕文本」拖入
                </div>
              )}
            </div>
          </div>

          {/* Row 2: V1 Video Track */}
          <div
            style={{ height: V1_H }}
            className="flex border-b border-white/8"
            onDragOver={(e) => handleTrackDragOver(e, 'V1')}
            onDragLeave={() => setDropHover((p) => (p?.track === 'V1' ? null : p))}
            onDrop={(e) => handleTrackDrop(e, 'V1')}
          >
            <div
              style={{ width: HEADER_W }}
              onClick={(e) => e.stopPropagation()}
              className="sticky left-0 z-10 flex shrink-0 items-center justify-between border-r border-white/10 bg-[#141720] px-2.5"
            >
              <div className="flex items-center gap-1.5 text-[11px] font-semibold text-white">
                <Film className="h-3.5 w-3.5 text-accent" />
                <span>V1 镜头</span>
              </div>
              {renderMixButtons('V1')}
            </div>
            <div
              className={`relative flex-1 transition-colors ${
                dropHover?.track === 'V1' ? 'bg-accent/12 ring-1 ring-inset ring-accent/50' : 'bg-white/[0.015]'
              }`}
            >
              {spec.video_clips.map(renderVideoClip)}
              {spec.video_clips.map(renderTransitionPill)}

              {/* Video scene_cut / motion anchor markers */}
              {videoMarkers.map((m, i) => (
                <div
                  key={`vm:${i}:${m.t}`}
                  style={{ left: m.t * pps }}
                  title={`${m.kind === 'scene_cut' ? '画面切点' : '动作峰值'} ${formatSec(m.t)}`}
                  className={`pointer-events-none absolute bottom-1 z-[3] h-2.5 w-[2px] rounded-full ${
                    m.kind === 'scene_cut' ? 'bg-rose-400' : 'bg-amber-300/85'
                  }`}
                />
              ))}

              {/* Reorder / Drop insertion indicator */}
              {reorderInsertX !== null && (
                <div
                  style={{ left: reorderInsertX }}
                  className="pointer-events-none absolute inset-y-0.5 z-[12] w-1 -translate-x-1/2 rounded-full bg-accent shadow-[0_0_8px_var(--lm-accent)]"
                />
              )}

              {spec.video_clips.length === 0 && (
                <div className="pointer-events-none flex h-full items-center pl-3 text-[11px] text-white/35">
                  将左侧「视频」或「图片」拖入 V1 主轨道
                </div>
              )}
            </div>
          </div>

          {/* Row 3: A1 Voice Track */}
          <div
            style={{ height: A1_H }}
            className="flex border-b border-white/8"
            onDragOver={(e) => handleTrackDragOver(e, 'A1')}
            onDragLeave={() => setDropHover((p) => (p?.track === 'A1' ? null : p))}
            onDrop={(e) => handleTrackDrop(e, 'A1')}
          >
            <div
              style={{ width: HEADER_W }}
              onClick={(e) => e.stopPropagation()}
              className="sticky left-0 z-10 flex shrink-0 items-center justify-between border-r border-white/10 bg-[#141720] px-2.5"
            >
              <div className="flex items-center gap-1.5 text-[11px] font-medium text-emerald-200">
                <Mic className="h-3.5 w-3.5 text-emerald-400" />
                <span>A1 配音</span>
              </div>
              {renderMixButtons('A1')}
            </div>
            <div
              className={`relative flex-1 transition-colors ${
                dropHover?.track === 'A1' ? 'bg-emerald-500/15 ring-1 ring-inset ring-emerald-400/50' : ''
              }`}
            >
              {spec.voice_clips.map((c) => renderAudioClipItem(c, 'voice'))}
              {voiceMarkers.map((m, i) => (
                <div
                  key={`vom:${i}:${m.t}`}
                  style={{ left: m.t * pps }}
                  title={`人声起音锚点 ${formatSec(m.t)}`}
                  className="pointer-events-none absolute bottom-0.5 z-[3] h-2 w-[1.5px] bg-rose-400/80"
                />
              ))}
              {spec.voice_clips.length === 0 && (
                <div className="pointer-events-none flex h-full items-center pl-3 text-[10px] text-white/25">
                  拖入旁白 / 对白音频（支持磁性锚定镜头）
                </div>
              )}
            </div>
          </div>

          {/* Row 4: A2 SFX Track (dynamic 1..4 lanes) */}
          <div
            style={{ height: a2TrackHeight }}
            className="flex border-b border-white/8"
            onDragOver={(e) => handleTrackDragOver(e, 'A2')}
            onDragLeave={() => setDropHover((p) => (p?.track === 'A2' ? null : p))}
            onDrop={(e) => handleTrackDrop(e, 'A2')}
          >
            <div
              style={{ width: HEADER_W }}
              onClick={(e) => e.stopPropagation()}
              className="sticky left-0 z-10 flex shrink-0 items-center justify-between border-r border-white/10 bg-[#141720] px-2.5"
            >
              <div className="flex items-center gap-1.5 text-[11px] font-medium text-amber-200">
                <Sparkles className="h-3.5 w-3.5 text-amber-400" />
                <span>A2 音效</span>
              </div>
              {renderMixButtons('A2')}
            </div>
            <div ref={a2TrackRef} className="relative flex-1 overflow-hidden">
              {Array.from({ length: a2LaneCount }, (_, ln) => (
                <div
                  key={ln}
                  style={{
                    top: ln * SFX_LANE_H,
                    height: a2LaneCount === 1 ? SFX_SINGLE_ROW_H : SFX_LANE_H,
                  }}
                  className={`pointer-events-none absolute inset-x-0 ${
                    ln < a2LaneCount - 1 ? 'border-b border-white/[0.04]' : ''
                  } transition-colors ${
                    dropHover?.track === 'A2' && dropHover.lane === ln
                      ? 'bg-amber-500/18 ring-1 ring-inset ring-amber-400/50'
                      : ''
                  }`}
                >
                  {(a2LaneCount > 1 || spec.sfx_clips.length > 0) && (
                    <span className="absolute top-1 left-1.5 font-mono text-[9px] text-white/18">
                      L{ln + 1}
                    </span>
                  )}
                </div>
              ))}
              {spec.sfx_clips.map((c) => renderAudioClipItem(c, 'sfx'))}
              {spec.sfx_clips.length === 0 && (
                <div
                  className={`pointer-events-none flex h-full items-center text-[10px] text-white/25 ${
                    a2LaneCount > 1 ? 'pl-7' : 'pl-3'
                  }`}
                >
                  从左侧「内置音效」或「画布音频」拖入音效卡点
                </div>
              )}
            </div>
          </div>

          {/* Row 5: A3 BGM Track */}
          <div
            style={{ height: A3_H }}
            className="flex border-b border-white/8"
            onDragOver={(e) => handleTrackDragOver(e, 'A3')}
            onDragLeave={() => setDropHover((p) => (p?.track === 'A3' ? null : p))}
            onDrop={(e) => handleTrackDrop(e, 'A3')}
          >
            <div
              style={{ width: HEADER_W }}
              onClick={(e) => e.stopPropagation()}
              className="sticky left-0 z-10 flex shrink-0 items-center justify-between border-r border-white/10 bg-[#141720] px-2.5"
            >
              <div className="flex items-center gap-1.5 text-[11px] font-medium text-sky-200">
                <Music className="h-3.5 w-3.5 text-sky-400" />
                <span>A3 配乐</span>
              </div>
              {renderMixButtons('A3')}
            </div>
            <div
              className={`relative flex-1 transition-colors ${
                dropHover?.track === 'A3' ? 'bg-sky-500/15 ring-1 ring-inset ring-sky-400/50' : ''
              }`}
            >
              {renderBgmBar()}
              {!spec.bgm && (
                <div className="pointer-events-none flex h-full items-center pl-3 text-[10px] text-white/25">
                  拖入音乐节点作为背景配乐（自动支持对白闪避与循环铺底）
                </div>
              )}
            </div>
          </div>
        </div>
      </div>

      {transitionPopoverNode}
    </section>
  );
}
