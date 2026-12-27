/**
 * Timeline preview playback engine.
 * - performance.now() master clock; video elements are slaves (drift > 60ms → correction).
 * - main + preload dual <video>; CSS approximations for xfade transitions & fade_black.
 * - Web Audio for decodable audio (same-origin / CORS-enabled / builtin SFX), LRU of 24 decoded buffers,
 *   gain envelopes for fades / volume / BGM ducking; HTMLAudioElement pool fallback when decode/CORS fails.
 * - 80ms throttled scrubbing; full cleanup when disabled or unmounted.
 */
import { type RefObject, useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { sfxAudioUrl } from '@/api/timeline';
import { useAudioPlaybackStore } from '@/store/useAudioPlaybackStore';
import { nativeDuckGain, voiceSpans } from './timelineAudio';
import {
  audioClipDuration,
  clamp,
  dbToGain,
  findClipIndexAt,
  sourceTimeAt,
} from './timelineMath';
import type {
  TimelineImageMotion,
  TimelineLayout,
  TimelineMediaInfo,
  TimelineSpec,
  TimelineVideoClip,
  TrackMixMap,
} from './types';

function computeImageMotionTransform(
  motion: TimelineImageMotion | undefined,
  progress: number,
  localTime: number,
): string {
  const p = clamp(progress, 0, 1);
  switch (motion ?? 'ken_burns_in') {
    case 'none':
      return '';
    case 'ken_burns_out':
      return `scale(${(1.12 - 0.12 * p).toFixed(4)})`;
    case 'pan_left':
      return `scale(1.12) translateX(${(-5.35 + 10.7 * p).toFixed(3)}%)`;
    case 'pan_right':
      return `scale(1.12) translateX(${(5.35 - 10.7 * p).toFixed(3)}%)`;
    case 'shake': {
      const dx = Math.sin(localTime * 19.3) * 0.9 + Math.cos(localTime * 11.7) * 0.5;
      const dy = Math.cos(localTime * 16.1) * 0.7 + Math.sin(localTime * 9.3) * 0.4;
      const rot = Math.sin(localTime * 13.7) * 0.45;
      return `scale(1.05) translate(${dx.toFixed(3)}%, ${dy.toFixed(3)}%) rotate(${rot.toFixed(3)}deg)`;
    }
    case 'ken_burns_in':
    default:
      return `scale(${(1 + 0.12 * p).toFixed(4)})`;
  }
}

function combineCssTransforms(outer: string, inner: string): string {
  const a = outer && outer !== 'none' ? outer : '';
  const b = inner && inner !== 'none' ? inner : '';
  if (a && b) return `${a} ${b}`;
  return a || b || 'none';
}

const DRIFT_SEC = 0.06;
const CORRECTION_COOLDOWN_MS = 300;
const SCRUB_THROTTLE_MS = 80;
const BUFFER_LRU = 24;
const DUCK_GAIN = 0.4;


type AudioTrack = 'A1' | 'A2' | 'A3';

interface AudioItem {
  key: string;
  url: string;
  track: AudioTrack;
  start: number;
  end: number;
  offset: number;
  gain: number;
  fadeIn: number;
  fadeOut: number;
  loop: boolean;
  ducking: boolean;
}

interface ScheduledSource {
  key: string;
  src: AudioBufferSourceNode;
  envGain: GainNode;
  volGain: GainNode;
}

function isAudible(mix: TrackMixMap, track: keyof TrackMixMap): boolean {
  const anySolo = Object.values(mix).some((m) => m.solo);
  if (anySolo) return mix[track].solo;
  return !mix[track].muted;
}

export interface UseTimelinePlaybackArgs {
  enabled: boolean;
  spec: TimelineSpec;
  layout: TimelineLayout;
  resolveMedia: (nodeId: string) => TimelineMediaInfo | null;
  trackMix: TrackMixMap;
  videoARef: RefObject<HTMLVideoElement | null>;
  videoBRef: RefObject<HTMLVideoElement | null>;
  imageARef?: RefObject<HTMLImageElement | null>;
  imageBRef?: RefObject<HTMLImageElement | null>;
  flashOverlayRef?: RefObject<HTMLDivElement | null>;
  loop: boolean;
}

export function useTimelinePlayback({
  enabled,
  spec,
  layout,
  resolveMedia,
  trackMix,
  videoARef,
  videoBRef,
  imageARef,
  imageBRef,
  flashOverlayRef,
  loop,
}: UseTimelinePlaybackArgs) {
  const [isPlaying, setIsPlaying] = useState(false);
  const [clampHint, setClampHint] = useState(false);
  const [audioFallback, setAudioFallback] = useState(false);

  const specRef = useRef(spec);
  specRef.current = spec;
  const duckSpansRef = useRef<ReturnType<typeof voiceSpans>>([]);
  duckSpansRef.current = useMemo(
    () => voiceSpans(spec.voice_clips, layout.total_duration_sec),
    [spec.voice_clips, layout.total_duration_sec],
  );
  const layoutRef = useRef(layout);
  layoutRef.current = layout;
  const resolveRef = useRef(resolveMedia);
  resolveRef.current = resolveMedia;
  const mixRef = useRef(trackMix);
  mixRef.current = trackMix;
  const loopRef = useRef(loop);
  loopRef.current = loop;

  const timeRef = useRef(0);
  const playingRef = useRef(false);
  const playTokenRef = useRef(0);
  const startPerfRef = useRef(0);
  const startTimeRef = useRef(0);
  const rafRef = useRef<number | null>(null);
  const subscribersRef = useRef(new Set<(t: number) => void>());
  const slotClipRef = useRef<[string | null, string | null]>([null, null]);
  const slotUrlRef = useRef<[string, string]>(['', '']);
  const slotKindRef = useRef<['video' | 'image' | null, 'video' | 'image' | null]>([null, null]);
  const slotInitCleanupRef = useRef<[(() => void) | null, (() => void) | null]>([null, null]);
  const slotSeekCleanupRef = useRef<[(() => void) | null, (() => void) | null]>([null, null]);
  const pendingSeekRef = useRef<[number | null, number | null]>([null, null]);
  const lastCorrectionRef = useRef<[number, number]>([0, 0]);
  const scrubTimerRef = useRef<number | null>(null);
  const lastScrubSyncRef = useRef(0);
  const clampHintRef = useRef(false);

  // Audio engine refs
  const ctxRef = useRef<AudioContext | null>(null);
  const trackGainRef = useRef<Partial<Record<AudioTrack, GainNode>>>({});
  const buffersRef = useRef(new Map<string, AudioBuffer>());
  const decodingRef = useRef(new Map<string, Promise<AudioBuffer | null>>());
  const failedUrlsRef = useRef(new Set<string>());
  const scheduledRef = useRef<ScheduledSource[]>([]);
  const sessionRef = useRef(0);
  const fallbackPoolRef = useRef(new Map<string, HTMLAudioElement>());

  /* -------------------------- audio items -------------------------- */

  const audioItems = useMemo<AudioItem[]>(() => {
    const items: AudioItem[] = [];
    const total = layout.total_duration_sec;
    for (const c of spec.voice_clips) {
      if (c.muted) continue;
      const url = resolveMedia(c.node_id)?.url || '';
      if (!url) continue;
      items.push({
        key: c.clip_id,
        url,
        track: 'A1',
        start: c.start_sec,
        end: Math.min(total, c.start_sec + audioClipDuration(c)),
        offset: c.in_sec,
        gain: dbToGain(c.volume_db),
        fadeIn: c.fade_in_sec,
        fadeOut: c.fade_out_sec,
        loop: false,
        ducking: false,
      });
    }
    for (const c of spec.sfx_clips) {
      if (c.muted) continue;
      const url =
        c.source_type === 'builtin_sfx' ? sfxAudioUrl(c.sfx_id) : resolveMedia(c.node_id || '')?.url || '';
      if (!url) continue;
      items.push({
        key: c.clip_id,
        url,
        track: 'A2',
        start: c.start_sec,
        end: Math.min(total, c.start_sec + audioClipDuration(c)),
        offset: c.in_sec,
        gain: dbToGain(c.volume_db),
        fadeIn: c.fade_in_sec,
        fadeOut: c.fade_out_sec,
        loop: false,
        ducking: false,
      });
    }
    const bgm = spec.bgm;
    if (bgm && !bgm.muted) {
      const url =
        bgm.source_type === 'builtin_sfx' ? sfxAudioUrl(bgm.sfx_id) : resolveMedia(bgm.node_id || '')?.url || '';
      if (url) {
        const bgmSrcDur =
          bgm.source_duration_sec ??
          (bgm.source_type === 'canvas_node' ? resolveMedia(bgm.node_id || '')?.durationSec : null);
        items.push({
          key: 'bgm',
          url,
          track: 'A3',
          start: 0,
          end:
            !bgm.loop && typeof bgmSrcDur === 'number' && bgmSrcDur > bgm.in_sec + 0.05
              ? Math.min(total, bgmSrcDur - bgm.in_sec)
              : total,
          offset: bgm.in_sec,
          gain: dbToGain(bgm.volume_db),
          fadeIn: bgm.fade_in_sec,
          fadeOut: bgm.fade_out_sec,
          loop: bgm.loop,
          ducking: bgm.ducking && spec.voice_clips.some((v) => !v.muted),
        });
      }
    }
    return items.filter((it) => it.end > it.start + 0.01);
  }, [spec, layout.total_duration_sec, resolveMedia]);

  const audioItemsRef = useRef(audioItems);
  audioItemsRef.current = audioItems;

  /**
   * Structural schedule signature (excludes `gain` so dragging volume sliders ramps GainNodes smoothly
   * without stopping/restarting AudioBufferSourceNodes or causing 120ms audio gaps).
   */
  const audioScheduleSig = useMemo(() => {
    const anyDucking = audioItems.some((it) => it.ducking);
    const duckSpans = anyDucking
      ? spec.voice_clips
          .filter((v) => !v.muted)
          .map((v) => [v.start_sec, audioClipDuration(v)] as const)
      : [];
    return JSON.stringify({
      items: audioItems.map((it) => [
        it.key,
        it.url,
        it.track,
        it.start,
        it.end,
        it.offset,
        it.fadeIn,
        it.fadeOut,
        it.loop,
        it.ducking,
      ]),
      duckSpans,
    });
  }, [audioItems, spec.voice_clips]);

  const prefetchUrlsSig = useMemo(
    () => JSON.stringify(Array.from(new Set(audioItems.map((it) => it.url))).slice(0, BUFFER_LRU)),
    [audioItems],
  );

  /* -------------------------- helpers -------------------------- */

  const notify = useCallback((t: number) => {
    for (const cb of subscribersRef.current) {
      try {
        cb(t);
      } catch {
        // ignore subscriber errors
      }
    }
  }, []);

  const setClamp = useCallback((v: boolean) => {
    if (clampHintRef.current !== v) {
      clampHintRef.current = v;
      setClampHint(v);
    }
  }, []);

  const pauseFallbackPool = useCallback(() => {
    for (const el of fallbackPoolRef.current.values()) {
      try {
        if (!el.paused) el.pause();
      } catch {
        // ignore
      }
    }
  }, []);

  const ensureCtx = useCallback((): AudioContext | null => {
    if (ctxRef.current) return ctxRef.current;
    const Ctor =
      typeof window !== 'undefined'
        ? window.AudioContext ||
          (window as unknown as { webkitAudioContext?: typeof AudioContext }).webkitAudioContext
        : undefined;
    if (!Ctor) return null;
    try {
      const ctx = new Ctor();
      const master = ctx.createGain();
      master.connect(ctx.destination);
      const tracks: Partial<Record<AudioTrack, GainNode>> = {};
      (['A1', 'A2', 'A3'] as AudioTrack[]).forEach((tk) => {
        const g = ctx.createGain();
        g.connect(master);
        tracks[tk] = g;
      });
      trackGainRef.current = tracks;
      ctxRef.current = ctx;
      return ctx;
    } catch {
      return null;
    }
  }, []);

  const applyTrackGains = useCallback(() => {
    const ctx = ctxRef.current;
    if (!ctx) return;
    const mix = mixRef.current;
    (['A1', 'A2', 'A3'] as AudioTrack[]).forEach((tk) => {
      const g = trackGainRef.current[tk];
      if (g) g.gain.setTargetAtTime(isAudible(mix, tk) ? 1 : 0, ctx.currentTime, 0.015);
    });
  }, []);

  const applyItemGains = useCallback(() => {
    const ctx = ctxRef.current;
    if (!ctx || scheduledRef.current.length === 0) return;
    const byKey = new Map(audioItemsRef.current.map((it) => [it.key, it.gain]));
    for (const entry of scheduledRef.current) {
      const nextGain = byKey.get(entry.key) ?? 0;
      try {
        entry.volGain.gain.setTargetAtTime(nextGain, ctx.currentTime, 0.015);
      } catch {
        // ignore
      }
    }
  }, []);

  const loadBuffer = useCallback(
    (url: string): Promise<AudioBuffer | null> => {
      const cached = buffersRef.current.get(url);
      if (cached) {
        buffersRef.current.delete(url);
        buffersRef.current.set(url, cached);
        return Promise.resolve(cached);
      }
      if (failedUrlsRef.current.has(url)) return Promise.resolve(null);
      const inflight = decodingRef.current.get(url);
      if (inflight) return inflight;
      const ctx = ensureCtx();
      if (!ctx) return Promise.resolve(null);
      const p: Promise<AudioBuffer | null> = Promise.resolve().then(async () => {
        try {
          const res = await fetch(url, { mode: 'cors', credentials: 'omit' });
          if (!res.ok) throw new Error(String(res.status));
          const arr = await res.arrayBuffer();
          if (ctxRef.current !== ctx) return null;
          const buf = await ctx.decodeAudioData(arr);
          if (ctxRef.current !== ctx) return null;
          buffersRef.current.set(url, buf);
          while (buffersRef.current.size > BUFFER_LRU) {
            const oldest = buffersRef.current.keys().next().value;
            if (oldest === undefined) break;
            buffersRef.current.delete(oldest);
          }
          return buf;
        } catch {
          if (ctxRef.current === ctx) {
            failedUrlsRef.current.add(url);
            setAudioFallback(true);
          }
          return null;
        } finally {
          if (decodingRef.current.get(url) === p) {
            decodingRef.current.delete(url);
          }
        }
      });
      decodingRef.current.set(url, p);
      return p;
    },
    [ensureCtx],
  );

  /** Normalized envelope factor (0..1 for fades + ducking, without static volume gain) at timeline time tl. */
  const normalizedEnvelopeAt = useCallback((it: AudioItem, tl: number): number => {
    let v = 1;
    if (it.fadeIn > 0 && tl < it.start + it.fadeIn) v *= clamp((tl - it.start) / it.fadeIn, 0, 1);
    if (it.fadeOut > 0 && tl > it.end - it.fadeOut) v *= clamp((it.end - tl) / it.fadeOut, 0, 1);
    if (it.ducking) {
      const voices = specRef.current.voice_clips.filter((c) => !c.muted);
      let duck = 1;
      for (const c of voices) {
        const s = c.start_sec;
        const e = c.start_sec + audioClipDuration(c);
        const ramp = 0.15;
        if (tl >= s - ramp && tl <= e + ramp) {
          const inF = tl < s ? (tl - (s - ramp)) / ramp : tl > e ? 1 - (tl - e) / ramp : 1;
          duck = Math.min(duck, 1 - (1 - DUCK_GAIN) * clamp(inF, 0, 1));
        }
      }
      v *= duck;
    }
    return v;
  }, []);

  /** Full linear gain (volume * envelope) of an item at timeline time tl. */
  const envelopeAt = useCallback(
    (it: AudioItem, tl: number): number => it.gain * normalizedEnvelopeAt(it, tl),
    [normalizedEnvelopeAt],
  );

  const scheduleItem = useCallback(
    (it: AudioItem, buf: AudioBuffer, t0: number) => {
      const ctx = ctxRef.current;
      const dest = trackGainRef.current[it.track];
      if (!ctx || !dest) return;
      if (it.end <= t0) return;
      const lead = 0.03;
      const ctxNow = ctx.currentTime + lead;
      const tlStart = Math.max(it.start, t0);
      const when = ctxNow + (tlStart - t0);
      let off = it.offset + (tlStart - it.start);
      const dur = it.end - tlStart;
      if (it.loop) {
        off = buf.duration > 0 ? off % buf.duration : 0;
      } else if (off >= buf.duration) {
        return;
      }
      const src = ctx.createBufferSource();
      src.buffer = buf;
      if (it.loop) {
        src.loop = true;
        src.loopStart = 0;
        src.loopEnd = buf.duration;
      }
      const envGain = ctx.createGain();
      const volGain = ctx.createGain();
      volGain.gain.setValueAtTime(it.gain, ctx.currentTime);
      const toCtx = (tl: number) => ctxNow + (tl - t0);
      // Envelope breakpoints
      const pts = new Set<number>([tlStart, it.end]);
      if (it.fadeIn > 0) pts.add(it.start + it.fadeIn);
      if (it.fadeOut > 0) pts.add(it.end - it.fadeOut);
      if (it.ducking) {
        for (const c of specRef.current.voice_clips) {
          if (c.muted) continue;
          const s = c.start_sec;
          const e = c.start_sec + audioClipDuration(c);
          [s - 0.15, s, e, e + 0.15].forEach((p) => pts.add(p));
        }
      }
      const sorted = [...pts].filter((p) => p >= tlStart && p <= it.end).sort((a, b) => a - b);
      envGain.gain.setValueAtTime(normalizedEnvelopeAt(it, tlStart), toCtx(tlStart));
      for (const p of sorted) {
        if (p <= tlStart) continue;
        envGain.gain.linearRampToValueAtTime(normalizedEnvelopeAt(it, p), toCtx(p));
      }
      src.connect(envGain);
      envGain.connect(volGain);
      volGain.connect(dest);
      try {
        if (it.loop) src.start(when, off);
        else src.start(when, off, Math.max(0.01, dur));
        if (it.loop) src.stop(toCtx(it.end));
      } catch {
        return;
      }
      const entry: ScheduledSource = { key: it.key, src, envGain, volGain };
      scheduledRef.current.push(entry);
      src.onended = () => {
        scheduledRef.current = scheduledRef.current.filter((e) => e !== entry);
        try {
          envGain.disconnect();
          volGain.disconnect();
        } catch {
          // ignore
        }
      };
    },
    [normalizedEnvelopeAt],
  );

  const stopScheduled = useCallback(() => {
    sessionRef.current += 1;
    for (const { src, envGain, volGain } of scheduledRef.current) {
      try {
        src.onended = null;
        src.stop();
      } catch {
        // ignore
      }
      try {
        src.disconnect();
        envGain.disconnect();
        volGain.disconnect();
      } catch {
        // ignore
      }
    }
    scheduledRef.current = [];
  }, []);

  const teardownAudioEngine = useCallback(() => {
    stopScheduled();
    for (const el of fallbackPoolRef.current.values()) {
      try {
        el.pause();
        el.removeAttribute('src');
        el.load();
      } catch {
        // ignore
      }
    }
    fallbackPoolRef.current.clear();
    buffersRef.current.clear();
    decodingRef.current.clear();
    failedUrlsRef.current.clear();
    trackGainRef.current = {};
    const ctx = ctxRef.current;
    ctxRef.current = null;
    if (ctx) {
      void ctx.close().catch(() => {});
    }
    setAudioFallback(false);
  }, [stopScheduled]);

  const scheduleAudio = useCallback(
    (t0: number) => {
      stopScheduled();
      const ctx = ensureCtx();
      if (!ctx) return;
      applyTrackGains();
      const session = sessionRef.current;
      for (const it of audioItemsRef.current) {
        if (it.end <= t0) continue;
        if (failedUrlsRef.current.has(it.url)) continue;
        const buf = buffersRef.current.get(it.url);
        if (buf) {
          scheduleItem(it, buf, t0);
        } else {
          void loadBuffer(it.url).then((b) => {
            if (!b || session !== sessionRef.current || !playingRef.current) return;
            const latestItem = audioItemsRef.current.find((cur) => cur.key === it.key) ?? it;
            scheduleItem(latestItem, b, timeRef.current);
          });
        }
      }
    },
    [applyTrackGains, ensureCtx, loadBuffer, scheduleItem, stopScheduled],
  );

  const syncFallbackAudio = useCallback(
    (t: number, playing: boolean) => {
      const pool = fallbackPoolRef.current;
      const mix = mixRef.current;
      const activeKeys = new Set<string>();
      let overUnity = false;
      for (const it of audioItemsRef.current) {
        if (!failedUrlsRef.current.has(it.url)) continue;
        const audible = isAudible(mix, it.track);
        const active = playing && audible && t >= it.start && t < it.end;
        let el = pool.get(it.key);
        if (!active) {
          if (el && !el.paused) el.pause();
          continue;
        }
        activeKeys.add(it.key);
        if (!el) {
          if (pool.size >= 12) continue;
          el = new Audio();
          el.preload = 'auto';
          pool.set(it.key, el);
        }
        if (el.getAttribute('data-src') !== it.url) {
          el.src = it.url;
          el.setAttribute('data-src', it.url);
          el.loop = it.loop;
        }
        let target = it.offset + (t - it.start);
        if (it.loop && Number.isFinite(el.duration) && el.duration > 0) target %= el.duration;
        if (Math.abs(el.currentTime - target) > 0.15) {
          try {
            el.currentTime = target;
          } catch {
            // ignore
          }
        }
        const g = envelopeAt(it, t);
        if (g > 1.001) overUnity = true;
        el.volume = clamp(g, 0, 1);
        if (el.paused) void el.play().catch(() => {});
      }
      for (const [key, el] of pool) {
        if (!activeKeys.has(key) && !el.paused) el.pause();
      }
      return overUnity;
    },
    [envelopeAt],
  );

  /* -------------------------- video / image sync -------------------------- */

  const clearSlotListeners = useCallback((slot: 0 | 1) => {
    slotInitCleanupRef.current[slot]?.();
    slotInitCleanupRef.current[slot] = null;
    slotSeekCleanupRef.current[slot]?.();
    slotSeekCleanupRef.current[slot] = null;
    pendingSeekRef.current[slot] = null;
  }, []);

  /**
   * Coalesce rapid paused/scrub seeks on `<video>`:
   * - If `el.readyState < 1`, store `pendingSeekSec` so the slot's metadata/data handler applies it once ready.
   * - If `el.seeking` is still `true`, overwrite `pendingSeekSec` and apply it on `seeked` instead of aborting
   *   in-flight HTTP MP4 Range requests (`net::ERR_ABORTED`).
   */
  const seekVideoSlot = useCallback((slot: 0 | 1, el: HTMLVideoElement, targetSec: number) => {
    const safeTarget = targetSec > 0 ? targetSec : 0.001;
    if (el.readyState < 1) {
      pendingSeekRef.current[slot] = safeTarget;
      return;
    }
    if (el.seeking) {
      pendingSeekRef.current[slot] = safeTarget;
      if (!slotSeekCleanupRef.current[slot]) {
        let fallbackTimer: number | null = null;
        const cleanup = () => {
          el.removeEventListener('seeked', onSeekFinished);
          el.removeEventListener('error', cleanup);
          el.removeEventListener('emptied', cleanup);
          if (fallbackTimer !== null) {
            window.clearTimeout(fallbackTimer);
            fallbackTimer = null;
          }
          if (slotSeekCleanupRef.current[slot] === cleanup) {
            slotSeekCleanupRef.current[slot] = null;
          }
        };
        const onSeekFinished = () => {
          cleanup();
          const nextPending = pendingSeekRef.current[slot];
          pendingSeekRef.current[slot] = null;
          if (playingRef.current || nextPending === null) return;
          if (Math.abs((el.currentTime || 0) - nextPending) > 0.015) {
            seekVideoSlot(slot, el, nextPending);
          }
        };
        el.addEventListener('seeked', onSeekFinished);
        el.addEventListener('error', cleanup);
        el.addEventListener('emptied', cleanup);
        fallbackTimer = window.setTimeout(() => {
          if (slotSeekCleanupRef.current[slot] === cleanup && !el.seeking) {
            onSeekFinished();
          }
        }, 500);
        slotSeekCleanupRef.current[slot] = cleanup;
      }
      return;
    }
    pendingSeekRef.current[slot] = null;
    try {
      el.currentTime = safeTarget;
    } catch {
      // ignore
    }
    lastCorrectionRef.current[slot] = performance.now();
  }, []);

  const isImageClip = useCallback((clip: TimelineVideoClip | null): boolean => {
    if (!clip) return false;
    if (clip.media_type === 'image') return true;
    return resolveRef.current(clip.node_id)?.modality === 'image';
  }, []);

  const loadSlot = useCallback(
    (
      slot: 0 | 1,
      clip: TimelineVideoClip | null,
      el: HTMLVideoElement | null,
      imgEl: HTMLImageElement | null,
    ) => {
      const id = clip?.clip_id ?? null;
      const asImage = isImageClip(clip);
      const kind: 'video' | 'image' | null = clip ? (asImage ? 'image' : 'video') : null;
      const url = clip ? resolveRef.current(clip.node_id)?.url || '' : '';
      if (
        slotClipRef.current[slot] === id &&
        slotUrlRef.current[slot] === url &&
        slotKindRef.current[slot] === kind
      ) {
        return;
      }
      clearSlotListeners(slot);
      slotClipRef.current[slot] = id;
      slotUrlRef.current[slot] = url;
      slotKindRef.current[slot] = kind;

      if (asImage) {
        if (el) {
          if (!el.paused) el.pause();
          el.muted = true;
          el.style.opacity = '0';
        }
        if (imgEl) {
          if (!url) {
            imgEl.removeAttribute('src');
            imgEl.style.opacity = '0';
          } else if (imgEl.getAttribute('src') !== url) {
            imgEl.src = url;
          }
        }
        return;
      }

      if (imgEl) {
        imgEl.style.opacity = '0';
        imgEl.style.transform = 'none';
        imgEl.style.clipPath = 'none';
      }
      if (!el) return;
      if (!url) {
        el.removeAttribute('src');
        try {
          el.load();
        } catch {
          // ignore
        }
        return;
      }
      const initialFrameSec = clip!.in_sec > 0 ? clip!.in_sec : 0.001;
      if (el.getAttribute('src') !== url) {
        el.src = url;
      }
      if (el.readyState >= 1) {
        seekVideoSlot(slot, el, initialFrameSec);
      } else {
        pendingSeekRef.current[slot] = initialFrameSec;
        const detachInit = () => {
          el.removeEventListener('loadedmetadata', onInitialReady);
          el.removeEventListener('loadeddata', onInitialReady);
          el.removeEventListener('error', detachInit);
          if (slotInitCleanupRef.current[slot] === detachInit) {
            slotInitCleanupRef.current[slot] = null;
          }
        };
        const onInitialReady = () => {
          if (el.readyState < 1) return;
          detachInit();
          if (slotClipRef.current[slot] !== id) return;
          if (!playingRef.current) {
            const targetSec = pendingSeekRef.current[slot] ?? initialFrameSec;
            pendingSeekRef.current[slot] = null;
            seekVideoSlot(slot, el, targetSec);
          }
        };
        el.addEventListener('loadedmetadata', onInitialReady);
        el.addEventListener('loadeddata', onInitialReady);
        el.addEventListener('error', detachInit);
        slotInitCleanupRef.current[slot] = detachInit;
      }
    },
    [clearSlotListeners, isImageClip, seekVideoSlot],
  );

  const syncVideo = useCallback(
    (t: number, playing: boolean, force: boolean) => {
      const els: [HTMLVideoElement | null, HTMLVideoElement | null] = [videoARef.current, videoBRef.current];
      const imgEls: [HTMLImageElement | null, HTMLImageElement | null] = [
        imageARef?.current ?? null,
        imageBRef?.current ?? null,
      ];
      const sp = specRef.current;
      const lay = layoutRef.current;
      const mix = mixRef.current;
      if (!els[0] || !els[1]) {
        pauseFallbackPool();
        return;
      }
      if (lay.clips.length === 0) {
        els.forEach((el) => {
          if (el) {
            el.pause();
            el.style.opacity = '0';
          }
        });
        imgEls.forEach((imgEl) => {
          if (imgEl) {
            imgEl.style.opacity = '0';
            imgEl.style.transform = 'none';
            imgEl.style.clipPath = 'none';
          }
        });
        pauseFallbackPool();
        return;
      }
      const tt = Math.min(t, Math.max(0, lay.total_duration_sec - 0.001));
      const idx = findClipIndexAt(lay, tt);
      const ownerLay = lay.clips[idx];
      const ownerClip = sp.video_clips[idx];
      const outIdx = idx > 0 && tt < lay.clips[idx - 1].end_sec ? idx - 1 : -1;
      const secondIdx = outIdx >= 0 ? outIdx : idx + 1 < lay.clips.length ? idx + 1 : -1;
      const secondClip = secondIdx >= 0 ? sp.video_clips[secondIdx] : null;
      const slots = slotClipRef.current;

      let ownerSlot: 0 | 1;
      if (slots[0] === ownerClip.clip_id) ownerSlot = 0;
      else if (slots[1] === ownerClip.clip_id) ownerSlot = 1;
      else if (secondClip && slots[0] === secondClip.clip_id) ownerSlot = 1;
      else if (secondClip && slots[1] === secondClip.clip_id) ownerSlot = 0;
      else ownerSlot = 0;
      const otherSlot = (ownerSlot ^ 1) as 0 | 1;
      loadSlot(ownerSlot, ownerClip, els[ownerSlot], imgEls[ownerSlot]);
      loadSlot(otherSlot, secondClip, els[otherSlot], imgEls[otherSlot]);

      const duckGain = sp.clip_audio_mode === 'duck' && isAudible(mix, 'A1') ? nativeDuckGain(duckSpansRef.current, tt) : 1;
      const v1Audible = isAudible(mix, 'V1') && sp.clip_audio_mode !== 'mute';
      let overUnity = false;
      const now = performance.now();

      const driveEl = (
        slot: 0 | 1,
        clip: TimelineVideoClip,
        clipIdx: number,
        visual: { opacity: number; transform: string; clipPath: string; z: number },
        audioFactor: number,
      ) => {
        const el = els[slot];
        const imgEl = imgEls[slot];
        const cl = lay.clips[clipIdx];
        if (isImageClip(clip)) {
          if (el) {
            if (!el.paused) el.pause();
            el.muted = true;
            el.style.opacity = '0';
          }
          if (imgEl) {
            const localTime = Math.max(0, tt - cl.start_sec);
            const progress = clamp(localTime / Math.max(0.001, cl.effective_duration_sec), 0, 1);
            const motionTf = computeImageMotionTransform(clip.motion, progress, localTime);
            imgEl.style.opacity = String(visual.opacity);
            imgEl.style.transform = combineCssTransforms(visual.transform, motionTf);
            imgEl.style.clipPath = visual.clipPath;
            imgEl.style.zIndex = String(visual.z);
          }
          return;
        }
        if (imgEl) {
          imgEl.style.opacity = '0';
          imgEl.style.transform = 'none';
          imgEl.style.clipPath = 'none';
        }
        if (!el) return;
        const { src, inHold } = sourceTimeAt(clip, cl, tt);
        const mediaDur =
          Number.isFinite(el.duration) && el.duration > 0 ? el.duration : null;
        const effSrc =
          mediaDur !== null ? Math.min(src, Math.max(0, mediaDur - 0.04)) : src;
        const atMediaEnd =
          mediaDur !== null &&
          (src >= mediaDur - 0.025 || (el.ended && src >= mediaDur - 0.15));
        const rate = clamp(clip.speed || 1, 0.5, 2);
        if (el.playbackRate !== rate) el.playbackRate = rate;
        const shouldPlay = playing && !inHold && !atMediaEnd;
        const drift = Math.abs((el.currentTime || 0) - effSrc);
        const canCorrect = force || now - lastCorrectionRef.current[slot] > CORRECTION_COOLDOWN_MS;
        if (shouldPlay) {
          pendingSeekRef.current[slot] = null;
          if (!el.seeking && ((drift > DRIFT_SEC && canCorrect) || el.ended)) {
            try {
              el.currentTime = effSrc;
            } catch {
              // ignore
            }
            lastCorrectionRef.current[slot] = now;
          }
          if (el.paused) void el.play().catch(() => {});
        } else {
          if (!el.paused) el.pause();
          const pausedTargetSrc = effSrc > 0 ? effSrc : 0.001;
          const pausedDrift = Math.abs((el.currentTime || 0) - pausedTargetSrc);
          const alreadyParkedAtEnd = el.ended && atMediaEnd && drift <= 0.12;
          if (el.readyState < 1) {
            pendingSeekRef.current[slot] = pausedTargetSrc;
          } else if (
            !alreadyParkedAtEnd &&
            (pausedDrift > 0.04 || (effSrc === 0 && el.currentTime === 0) || (el.ended && !atMediaEnd)) &&
            canCorrect
          ) {
            seekVideoSlot(slot, el, pausedTargetSrc);
          }
        }
        const rawGain = clip.muted || !v1Audible ? 0 : dbToGain(clip.volume_db);
        if (rawGain > 1.001 && audioFactor > 0) overUnity = true;
        const vol = clamp(rawGain * audioFactor * duckGain, 0, 1);
        el.muted = vol <= 0.0001;
        el.volume = vol;
        el.style.opacity = String(visual.opacity);
        el.style.transform = visual.transform;
        el.style.clipPath = visual.clipPath;
        el.style.zIndex = String(visual.z);
      };

      // Owner visuals
      let ownerOpacity = 1;
      let ownerTransform = 'none';
      let ownerClipPath = 'none';
      let outTransform = 'none';
      let outOpacity = 1;
      let ownerAudio = 1;
      let outAudio = 0;
      let flash = 0;
      const local = tt - ownerLay.start_sec;
      if (outIdx >= 0 && ownerLay.transition_sec > 0) {
        const p = clamp(local / ownerLay.transition_sec, 0, 1);
        ownerAudio = p;
        outAudio = 1 - p;
        switch (ownerLay.transition_type) {
          case 'dissolve':
            ownerOpacity = p;
            break;
          case 'fadewhite':
            ownerOpacity = p < 0.5 ? 0 : 1;
            outOpacity = p < 0.5 ? 1 : 0;
            flash = 1 - Math.abs(2 * p - 1);
            break;
          case 'wipeleft':
            ownerClipPath = `inset(0 0 0 ${((1 - p) * 100).toFixed(2)}%)`;
            break;
          case 'slideleft':
            ownerTransform = `translateX(${((1 - p) * 100).toFixed(2)}%)`;
            outTransform = `translateX(${(-p * 100).toFixed(2)}%)`;
            break;
          case 'circleopen':
            ownerClipPath = `circle(${(p * 75).toFixed(2)}% at 50% 50%)`;
            break;
          default:
            ownerOpacity = p;
        }
      }
      // fade_black in (owner) / out (towards next fade_black clip)
      if (idx > 0 && ownerLay.transition_type === 'fade_black' && ownerLay.transition_sec > 0) {
        const f = clamp(local / ownerLay.transition_sec, 0, 1);
        ownerOpacity *= f;
        ownerAudio *= f;
      }
      const nextLay = lay.clips[idx + 1];
      if (nextLay && nextLay.transition_type === 'fade_black' && nextLay.transition_sec > 0) {
        const half = nextLay.transition_sec;
        const remain = ownerLay.end_sec - tt;
        if (remain < half) {
          const f = clamp(remain / half, 0, 1);
          ownerOpacity *= f;
          ownerAudio *= f;
        }
      }

      driveEl(
        ownerSlot,
        ownerClip,
        idx,
        { opacity: ownerOpacity, transform: ownerTransform, clipPath: ownerClipPath, z: 2 },
        ownerAudio,
      );
      if (outIdx >= 0 && secondClip) {
        driveEl(
          otherSlot,
          secondClip,
          outIdx,
          { opacity: outOpacity, transform: outTransform, clipPath: 'none', z: 1 },
          outAudio,
        );
      } else {
        const el = els[otherSlot];
        const imgEl = imgEls[otherSlot];
        if (imgEl) {
          imgEl.style.opacity = '0';
          imgEl.style.transform = 'none';
          imgEl.style.clipPath = 'none';
          imgEl.style.zIndex = '1';
        }
        if (el) {
          if (!el.paused) el.pause();
          el.style.opacity = '0';
          el.style.transform = 'none';
          el.style.clipPath = 'none';
          el.style.zIndex = '1';
          el.muted = true;
          if (
            secondClip &&
            !isImageClip(secondClip) &&
            el.readyState >= 1 &&
            !el.seeking &&
            Math.abs(el.currentTime - secondClip.in_sec) > 0.1 &&
            now - lastCorrectionRef.current[otherSlot] > CORRECTION_COOLDOWN_MS
          ) {
            seekVideoSlot(otherSlot, el, secondClip.in_sec);
          }
        }
      }
      const overlay = flashOverlayRef?.current;
      if (overlay) overlay.style.opacity = flash > 0 ? String(flash) : '0';

      const fbOver = syncFallbackAudio(tt, playing);
      setClamp(overUnity || fbOver);
    },
    [
      flashOverlayRef,
      imageARef,
      imageBRef,
      isImageClip,
      loadSlot,
      pauseFallbackPool,
      seekVideoSlot,
      setClamp,
      syncFallbackAudio,
      videoARef,
      videoBRef,
    ],
  );

  /* -------------------------- clock -------------------------- */

  const stopRaf = useCallback(() => {
    if (rafRef.current !== null) {
      cancelAnimationFrame(rafRef.current);
      rafRef.current = null;
    }
  }, []);

  const pause = useCallback(() => {
    playTokenRef.current += 1;
    pauseFallbackPool();
    if (!playingRef.current && rafRef.current === null) {
      return;
    }
    playingRef.current = false;
    setIsPlaying(false);
    stopRaf();
    stopScheduled();
    syncVideo(timeRef.current, false, true);
  }, [pauseFallbackPool, stopRaf, stopScheduled, syncVideo]);

  const tick = useCallback(() => {
    if (!playingRef.current) return;
    const total = layoutRef.current.total_duration_sec;
    let t = startTimeRef.current + (performance.now() - startPerfRef.current) / 1000;
    if (t >= total) {
      if (loopRef.current && total > 0) {
        t = 0;
        startTimeRef.current = 0;
        startPerfRef.current = performance.now();
        timeRef.current = 0;
        scheduleAudio(0);
        syncVideo(0, true, true);
        notify(0);
        rafRef.current = requestAnimationFrame(tick);
        return;
      }
      timeRef.current = total;
      notify(total);
      pause();
      return;
    }
    timeRef.current = t;
    syncVideo(t, true, false);
    notify(t);
    rafRef.current = requestAnimationFrame(tick);
  }, [notify, pause, scheduleAudio, syncVideo]);

  const play = useCallback(() => {
    const total = layoutRef.current.total_duration_sec;
    if (total <= 0 || playingRef.current) return;
    useAudioPlaybackStore.getState().stop();
    if (timeRef.current >= total - 0.05) timeRef.current = 0;
    const ctx = ensureCtx();
    const resumeP =
      ctx && ctx.state === 'suspended' ? ctx.resume().catch(() => {}) : null;
    const token = ++playTokenRef.current;
    playingRef.current = true;
    setIsPlaying(true);
    stopRaf();

    const startClock = () => {
      if (!playingRef.current || playTokenRef.current !== token) return;
      startPerfRef.current = performance.now();
      startTimeRef.current = timeRef.current;
      scheduleAudio(timeRef.current);
      syncVideo(timeRef.current, true, true);
      stopRaf();
      rafRef.current = requestAnimationFrame(tick);
    };

    if (resumeP) {
      void Promise.race([
        resumeP,
        new Promise<void>((r) => {
          window.setTimeout(r, 200);
        }),
      ]).then(startClock);
    } else {
      startClock();
    }
  }, [ensureCtx, scheduleAudio, stopRaf, syncVideo, tick]);

  const toggle = useCallback(() => {
    if (playingRef.current) pause();
    else play();
  }, [pause, play]);

  const seek = useCallback(
    (tRaw: number, opts?: { scrub?: boolean }) => {
      const total = layoutRef.current.total_duration_sec;
      const t = clamp(tRaw, 0, Math.max(0, total));
      timeRef.current = t;
      if (playingRef.current) {
        startPerfRef.current = performance.now();
        startTimeRef.current = t;
        scheduleAudio(t);
        syncVideo(t, true, true);
        notify(t);
        return;
      }
      if (!opts?.scrub) {
        if (scrubTimerRef.current !== null) {
          window.clearTimeout(scrubTimerRef.current);
          scrubTimerRef.current = null;
        }
        syncVideo(t, false, true);
        lastScrubSyncRef.current = performance.now();
        notify(t);
        return;
      }
      const now = performance.now();
      const since = now - lastScrubSyncRef.current;
      if (since >= SCRUB_THROTTLE_MS) {
        lastScrubSyncRef.current = now;
        syncVideo(t, false, true);
        notify(t);
      } else {
        notify(t);
        if (scrubTimerRef.current === null) {
          scrubTimerRef.current = window.setTimeout(() => {
            scrubTimerRef.current = null;
            lastScrubSyncRef.current = performance.now();
            syncVideo(timeRef.current, false, true);
            notify(timeRef.current);
          }, SCRUB_THROTTLE_MS - since);
        }
      }
    },
    [notify, scheduleAudio, syncVideo],
  );

  const getTime = useCallback(() => timeRef.current, []);

  const subscribe = useCallback((cb: (t: number) => void) => {
    subscribersRef.current.add(cb);
    cb(timeRef.current);
    return () => {
      subscribersRef.current.delete(cb);
    };
  }, []);

  /* -------------------------- reactions -------------------------- */

  // Track mute/solo → audio gains immediately
  useEffect(() => {
    applyTrackGains();
    if (!playingRef.current) syncVideo(timeRef.current, false, false);
  }, [trackMix, applyTrackGains, syncVideo]);

  // Smooth per-item gain ramp on volume slider edits without rescheduling AudioBufferSourceNodes
  useEffect(() => {
    if (!enabled) return;
    applyItemGains();
  }, [audioItems, enabled, applyItemGains]);

  // Structural audio schedule change → reschedule Web Audio (debounced)
  useEffect(() => {
    if (!enabled) return;
    const timer = window.setTimeout(() => {
      if (playingRef.current) scheduleAudio(timeRef.current);
    }, 120);
    return () => window.clearTimeout(timer);
  }, [audioScheduleSig, enabled, scheduleAudio]);

  // Video layout / spec change → clamp playhead and sync frame (without touching scheduled Web Audio!)
  useEffect(() => {
    if (!enabled) return;
    const total = layoutRef.current.total_duration_sec;
    if (timeRef.current > total) {
      timeRef.current = total;
      notify(total);
    }
    if (!playingRef.current) {
      syncVideo(timeRef.current, false, true);
      notify(timeRef.current);
    }
  }, [spec, layout, enabled, notify, syncVideo]);

  // Prefetch / decode audio buffers lazily once enabled
  useEffect(() => {
    if (!enabled) return;
    let urls: string[] = [];
    try {
      urls = JSON.parse(prefetchUrlsSig) as string[];
    } catch {
      urls = [];
    }
    if (urls.length === 0) return;
    for (const u of urls) void loadBuffer(u);
  }, [prefetchUrlsSig, enabled, loadBuffer]);

  // Disable → stop everything and release AudioContext + decoded PCM buffers + fallback pool
  useEffect(() => {
    if (!enabled) {
      pause();
      clearSlotListeners(0);
      clearSlotListeners(1);
      teardownAudioEngine();
      timeRef.current = 0;
      slotClipRef.current = [null, null];
      slotUrlRef.current = ['', ''];
      slotKindRef.current = [null, null];
    }
  }, [clearSlotListeners, enabled, pause, teardownAudioEngine]);

  // Unmount cleanup
  useEffect(() => {
    return () => {
      playTokenRef.current += 1;
      playingRef.current = false;
      clearSlotListeners(0);
      clearSlotListeners(1);
      if (rafRef.current !== null) cancelAnimationFrame(rafRef.current);
      if (scrubTimerRef.current !== null) window.clearTimeout(scrubTimerRef.current);
      teardownAudioEngine();
    };
  }, [clearSlotListeners, teardownAudioEngine]);

  return {
    isPlaying,
    play,
    pause,
    toggle,
    seek,
    getTime,
    subscribe,
    clampHint,
    audioFallback,
  };
}

export type TimelinePlaybackApi = ReturnType<typeof useTimelinePlayback>;
