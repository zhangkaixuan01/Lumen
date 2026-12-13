import { create } from 'zustand';

/**
 * Shared canvas-level audio playback controller (`FE-C-P0-4`).
 * Owns a single imperative `HTMLAudioElement` (`preload = 'none'`) so panning an AudioMediaNode
 * outside the viewport or switching LOD under `onlyRenderVisibleElements` never kills playback,
 * and idle audio nodes allocate zero `WebMediaPlayer` instances.
 */

interface AudioPlaybackStoreState {
  activeNodeId: string | null;
  activeUrl: string | null;
  isPlaying: boolean;
  currentTime: number;
  duration: number;
  muted: boolean;
  playbackRate: number;

  toggle: (
    nodeId: string,
    url: string,
    fallbackDuration?: number,
    opts?: { muted?: boolean; playbackRate?: number },
  ) => void;
  play: (
    nodeId: string,
    url: string,
    fallbackDuration?: number,
    opts?: { muted?: boolean; playbackRate?: number },
  ) => void;
  pause: () => void;
  seek: (nodeId: string, time: number) => void;
  stop: () => void;
  stopIfNode: (nodeId: string) => void;
  setMuted: (muted: boolean) => void;
  setPlaybackRate: (rate: number) => void;
}

let sharedAudioEl: HTMLAudioElement | null = null;
let probingDuration = false;
let resumePlayAfterProbe = false;
let pendingSeekTime: number | null = null;

function getSharedAudioEl(
  set: (
    partial:
      | AudioPlaybackStoreState
      | Partial<AudioPlaybackStoreState>
      | ((s: AudioPlaybackStoreState) => AudioPlaybackStoreState | Partial<AudioPlaybackStoreState>),
  ) => void,
  get: () => AudioPlaybackStoreState,
): HTMLAudioElement | null {
  if (typeof window === 'undefined' || typeof Audio === 'undefined') {
    return null;
  }
  if (sharedAudioEl) return sharedAudioEl;

  const el = new Audio();
  el.preload = 'none';

  el.addEventListener('loadedmetadata', () => {
    if (el.readyState < 1 || !get().activeNodeId) return;
    const state = get();
    el.muted = state.muted;
    el.playbackRate = state.playbackRate;
    let resolvedDuration = state.duration;
    if (Number.isFinite(el.duration) && el.duration > 0) {
      resolvedDuration = el.duration;
      set({ duration: el.duration });
    } else if (el.duration === Infinity) {
      if (el.seekable && el.seekable.length > 0) {
        const end = el.seekable.end(el.seekable.length - 1);
        if (Number.isFinite(end) && end > 0) {
          resolvedDuration = end;
          set({ duration: end });
        }
      }
      // Run the 1e101 Chromium Infinity-duration probe ONLY when actively playing
      if (!probingDuration && (!el.paused || state.isPlaying)) {
        probingDuration = true;
        resumePlayAfterProbe = !el.paused || state.isPlaying;
        try {
          el.currentTime = 1e101;
        } catch {
          probingDuration = false;
          resumePlayAfterProbe = false;
        }
      }
    }
    if (pendingSeekTime !== null && !probingDuration) {
      const targetTime =
        resolvedDuration > 0
          ? Math.min(resolvedDuration, Math.max(0, pendingSeekTime))
          : Math.max(0, pendingSeekTime);
      pendingSeekTime = null;
      try {
        el.currentTime = targetTime;
        set({ currentTime: targetTime });
      } catch {
        // ignore seek errors
      }
    }
  });

  el.addEventListener('durationchange', () => {
    if (!get().activeNodeId) return;
    if (Number.isFinite(el.duration) && el.duration > 0) {
      set({ duration: el.duration });
      if (probingDuration) {
        probingDuration = false;
        const shouldResume = resumePlayAfterProbe;
        resumePlayAfterProbe = false;
        const targetTime =
          pendingSeekTime !== null
            ? Math.min(el.duration, Math.max(0, pendingSeekTime))
            : 0;
        pendingSeekTime = null;
        try {
          el.currentTime = targetTime;
        } catch {
          // ignore
        }
        set({ currentTime: targetTime });
        if (shouldResume && el.paused) {
          void el.play().catch(() => {
            set({ isPlaying: false });
          });
        }
      }
    } else if (el.seekable && el.seekable.length > 0) {
      const end = el.seekable.end(el.seekable.length - 1);
      if (Number.isFinite(end) && end > 0) {
        set({ duration: end });
      }
    }
  });

  el.addEventListener('timeupdate', () => {
    if (!get().activeNodeId) return;
    if (probingDuration) {
      probingDuration = false;
      const shouldResume = resumePlayAfterProbe;
      resumePlayAfterProbe = false;
      let resolvedDur = get().duration;
      if (Number.isFinite(el.duration) && el.duration > 0) {
        resolvedDur = el.duration;
        set({ duration: el.duration });
      } else if (el.seekable && el.seekable.length > 0) {
        const end = el.seekable.end(el.seekable.length - 1);
        if (Number.isFinite(end) && end > 0) {
          resolvedDur = end;
          set({ duration: end });
        }
      }
      const targetTime =
        pendingSeekTime !== null
          ? resolvedDur > 0
            ? Math.min(resolvedDur, Math.max(0, pendingSeekTime))
            : Math.max(0, pendingSeekTime)
          : 0;
      pendingSeekTime = null;
      try {
        el.currentTime = targetTime;
      } catch {
        // ignore
      }
      set({ currentTime: targetTime });
      if (shouldResume && el.paused) {
        void el.play().catch(() => {
          set({ isPlaying: false });
        });
      }
      return;
    }
    if (pendingSeekTime !== null && el.readyState < 1) {
      return;
    }
    const ct = Number.isFinite(el.currentTime) ? el.currentTime : 0;
    set((s) => ({
      currentTime: ct,
      duration: ct > s.duration ? ct : s.duration,
    }));
  });

  el.addEventListener('play', () => {
    if (!el.paused && get().activeNodeId) {
      set({ isPlaying: true });
    }
  });

  el.addEventListener('pause', () => {
    if (!probingDuration && el.paused) {
      set({ isPlaying: false });
    }
  });

  el.addEventListener('ended', () => {
    if (probingDuration || !el.ended) return;
    pendingSeekTime = null;
    set({ isPlaying: false, currentTime: 0 });
  });

  el.addEventListener('error', () => {
    if (!el.error) return;
    probingDuration = false;
    resumePlayAfterProbe = false;
    pendingSeekTime = null;
    set({ isPlaying: false });
  });

  sharedAudioEl = el;
  return el;
}

export const useAudioPlaybackStore = create<AudioPlaybackStoreState>()((set, get) => ({
  activeNodeId: null,
  activeUrl: null,
  isPlaying: false,
  currentTime: 0,
  duration: 0,
  muted: false,
  playbackRate: 1,

  toggle: (nodeId, url, fallbackDuration, opts) => {
    const state = get();
    if (state.activeNodeId === nodeId && state.activeUrl === url && state.isPlaying) {
      state.pause();
      return;
    }
    state.play(nodeId, url, fallbackDuration, opts);
  },

  play: (nodeId, url, fallbackDuration, opts) => {
    if (!nodeId || !url) return;
    const el = getSharedAudioEl(set, get);
    if (!el) return;

    const state = get();
    const nextMuted = opts?.muted !== undefined ? opts.muted : state.muted;
    const nextRate = opts?.playbackRate !== undefined ? opts.playbackRate : state.playbackRate;
    const isSameTrack = state.activeNodeId === nodeId && state.activeUrl === url;

    probingDuration = false;
    resumePlayAfterProbe = false;

    if (!isSameTrack) {
      pendingSeekTime = null;
      try {
        el.pause();
      } catch {
        // ignore
      }
      el.src = url;
      el.currentTime = 0;
      const initDur =
        typeof fallbackDuration === 'number' && Number.isFinite(fallbackDuration) && fallbackDuration > 0
          ? fallbackDuration
          : 0;
      set({
        activeNodeId: nodeId,
        activeUrl: url,
        currentTime: 0,
        duration: initDur,
        muted: nextMuted,
        playbackRate: nextRate,
        isPlaying: true,
      });
    } else {
      const nextDur =
        state.duration > 0
          ? state.duration
          : typeof fallbackDuration === 'number' && Number.isFinite(fallbackDuration) && fallbackDuration > 0
            ? fallbackDuration
            : 0;
      set({
        duration: nextDur,
        muted: nextMuted,
        playbackRate: nextRate,
        isPlaying: true,
      });
    }

    el.muted = nextMuted;
    el.playbackRate = nextRate;

    void el.play().catch(() => {
      if (get().activeNodeId === nodeId && get().activeUrl === url) {
        set({ isPlaying: false });
      }
    });
  },

  pause: () => {
    probingDuration = false;
    resumePlayAfterProbe = false;
    if (sharedAudioEl) {
      try {
        sharedAudioEl.pause();
      } catch {
        // ignore
      }
    }
    set({ isPlaying: false });
  },

  seek: (nodeId, time) => {
    const state = get();
    if (!sharedAudioEl || state.activeNodeId !== nodeId) return;
    const clamped = Math.max(
      0,
      Number.isFinite(time)
        ? state.duration > 0
          ? Math.min(state.duration, time)
          : time
        : 0,
    );
    if (sharedAudioEl.readyState < 1 || probingDuration) {
      pendingSeekTime = clamped;
      set({ currentTime: clamped });
      return;
    }
    pendingSeekTime = null;
    try {
      sharedAudioEl.currentTime = clamped;
      set({ currentTime: clamped });
    } catch {
      // Queue seek for loadedmetadata if element rejected immediate currentTime write
      pendingSeekTime = clamped;
    }
  },

  stop: () => {
    probingDuration = false;
    resumePlayAfterProbe = false;
    pendingSeekTime = null;
    if (sharedAudioEl) {
      try {
        sharedAudioEl.pause();
        sharedAudioEl.removeAttribute('src');
        sharedAudioEl.load();
      } catch {
        // ignore teardown errors
      }
    }
    set({
      activeNodeId: null,
      activeUrl: null,
      isPlaying: false,
      currentTime: 0,
      duration: 0,
    });
  },

  stopIfNode: (nodeId) => {
    if (get().activeNodeId === nodeId) {
      get().stop();
    }
  },

  setMuted: (muted) => {
    if (sharedAudioEl) {
      sharedAudioEl.muted = muted;
    }
    set({ muted });
  },

  setPlaybackRate: (rate) => {
    const safeRate = Number.isFinite(rate) && rate > 0 ? rate : 1;
    if (sharedAudioEl) {
      sharedAudioEl.playbackRate = safeRate;
    }
    set({ playbackRate: safeRate });
  },
}));
