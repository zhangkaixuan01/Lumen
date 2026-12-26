import {
  type MouseEvent as ReactMouseEvent,
  type PointerEvent as ReactPointerEvent,
  memo,
  useRef,
} from 'react';
import { Pause, Play, Volume2, VolumeX } from 'lucide-react';
import { useAudioPlaybackStore } from '@/store/useAudioPlaybackStore';

export const WAVEFORM_BAR_HEIGHTS: readonly number[] = [
  26, 48, 34, 72, 54, 88, 42, 78, 94, 58, 38, 82, 64, 96, 50, 74, 44, 86, 62, 40, 70, 52, 36, 28,
];

export function formatAudioTime(rawSec: number): string {
  if (!Number.isFinite(rawSec) || rawSec <= 0) return '00:00';
  if (rawSec < 1) {
    const tenths = Math.max(1, Math.round(rawSec * 10));
    return tenths >= 10 ? '1.0s' : `0.${tenths}s`;
  }
  const total = Math.floor(rawSec);
  const mins = Math.floor(total / 60);
  const secs = total % 60;
  return `${String(mins).padStart(2, '0')}:${String(secs).padStart(2, '0')}`;
}

export const AudioPlaybackScrubber = memo(function AudioPlaybackScrubber({
  nodeId,
  audioUrl,
  metaDuration,
  isBusy,
  gracefulLanding,
  gracefulLandingMessage,
  progress,
}: {
  nodeId: string;
  audioUrl: string;
  metaDuration: number;
  isBusy: boolean;
  gracefulLanding?: boolean;
  gracefulLandingMessage?: string;
  progress: number;
}) {
  const isPlaying = useAudioPlaybackStore(
    (s) => s.activeNodeId === nodeId && s.activeUrl === audioUrl && s.isPlaying,
  );
  const currentTime = useAudioPlaybackStore((s) =>
    s.activeNodeId === nodeId && s.activeUrl === audioUrl ? s.currentTime : 0,
  );
  const storeDuration = useAudioPlaybackStore((s) =>
    s.activeNodeId === nodeId && s.activeUrl === audioUrl ? s.duration : 0,
  );
  const isMuted = useAudioPlaybackStore((s) => s.muted);
  const playbackRate = useAudioPlaybackStore((s) => s.playbackRate);

  const waveformRef = useRef<HTMLDivElement | null>(null);
  const isScrubbingRef = useRef(false);

  const effectiveDuration = storeDuration > 0 ? storeDuration : metaDuration;
  const playbackRatio =
    effectiveDuration > 0 ? Math.min(1, Math.max(0, currentTime / effectiveDuration)) : 0;

  const handleTogglePlay = (e: ReactMouseEvent<HTMLButtonElement>) => {
    e.stopPropagation();
    if (!audioUrl) return;
    useAudioPlaybackStore.getState().toggle(nodeId, audioUrl, metaDuration);
  };

  const seekWaveformAtClientX = (clientX: number) => {
    const box = waveformRef.current?.getBoundingClientRect();
    if (!box || box.width <= 0) return;
    const st = useAudioPlaybackStore.getState();
    const isSame = st.activeNodeId === nodeId && st.activeUrl === audioUrl;
    const effDur = isSame && st.duration > 0 ? st.duration : metaDuration;
    if (effDur <= 0) return;
    const r = Math.min(1, Math.max(0, (clientX - box.left) / box.width));
    const nextTime = r * effDur;
    if (!isSame) {
      st.play(nodeId, audioUrl, metaDuration);
    }
    useAudioPlaybackStore.getState().seek(nodeId, nextTime);
  };

  const handleWaveformPointerDown = (e: ReactPointerEvent<HTMLDivElement>) => {
    e.stopPropagation();
    e.preventDefault();
    waveformRef.current?.focus({ preventScroll: true });
    isScrubbingRef.current = true;
    try {
      e.currentTarget.setPointerCapture(e.pointerId);
    } catch {
      // ignore synthetic pointer events
    }
    seekWaveformAtClientX(e.clientX);
  };

  const handleWaveformPointerMove = (e: ReactPointerEvent<HTMLDivElement>) => {
    if (!isScrubbingRef.current) return;
    e.stopPropagation();
    seekWaveformAtClientX(e.clientX);
  };

  const handleWaveformPointerEnd = (e: ReactPointerEvent<HTMLDivElement>) => {
    if (!isScrubbingRef.current) return;
    isScrubbingRef.current = false;
    e.stopPropagation();
    try {
      if (e.currentTarget.hasPointerCapture(e.pointerId)) {
        e.currentTarget.releasePointerCapture(e.pointerId);
      }
    } catch {
      // ignore
    }
  };

  const handleToggleMute = (e: ReactMouseEvent<HTMLButtonElement>) => {
    e.stopPropagation();
    const st = useAudioPlaybackStore.getState();
    st.setMuted(!st.muted);
  };

  const handleCyclePlaybackRate = (e: ReactMouseEvent<HTMLButtonElement>) => {
    e.stopPropagation();
    const st = useAudioPlaybackStore.getState();
    const curRate = st.playbackRate;
    const nextRate: 1 | 1.5 | 2 = curRate === 1 ? 1.5 : curRate === 1.5 ? 2 : 1;
    st.setPlaybackRate(nextRate);
  };

  return (
    <>
      {/* Custom Play/Pause + Interactive 24-Bar Waveform */}
      <div className="nodrag flex items-center gap-3 py-1">
        <button
          type="button"
          onPointerDown={(e) => e.stopPropagation()}
          onClick={handleTogglePlay}
          title={isPlaying ? '暂停' : '播放'}
          aria-label={isPlaying ? '暂停' : '播放'}
          style={{
            backgroundColor: 'color-mix(in srgb, var(--lm-mod-audio) 16%, transparent)',
            color: 'var(--lm-mod-audio)',
          }}
          className="nodrag flex h-8 w-8 shrink-0 items-center justify-center rounded-[8px] transition-opacity hover:opacity-85 cursor-pointer"
        >
          {isPlaying ? (
            <Pause className="h-4 w-4" strokeWidth={2} />
          ) : (
            <Play className="h-4 w-4" strokeWidth={2} />
          )}
        </button>

        <div
          ref={waveformRef}
          role="slider"
          tabIndex={0}
          aria-label="音频进度条"
          aria-valuemin={0}
          aria-valuemax={Math.round(effectiveDuration || 0)}
          aria-valuenow={Math.round(currentTime)}
          onPointerDown={handleWaveformPointerDown}
          onPointerMove={handleWaveformPointerMove}
          onPointerUp={handleWaveformPointerEnd}
          onPointerCancel={handleWaveformPointerEnd}
          onClick={(e) => e.stopPropagation()}
          onKeyDown={(e) => {
            if (!audioUrl) return;
            const st = useAudioPlaybackStore.getState();
            if (e.key === ' ' || e.code === 'Space') {
              e.preventDefault();
              e.stopPropagation();
              st.toggle(nodeId, audioUrl, metaDuration);
              return;
            }
            const isSame = st.activeNodeId === nodeId && st.activeUrl === audioUrl;
            const effDur = isSame && st.duration > 0 ? st.duration : metaDuration;
            if (effDur <= 0) return;
            const baseTime = isSame ? st.currentTime : 0;
            if (e.key === 'ArrowRight') {
              e.preventDefault();
              e.stopPropagation();
              if (!isSame) st.play(nodeId, audioUrl, metaDuration);
              useAudioPlaybackStore.getState().seek(nodeId, Math.min(effDur, baseTime + 2));
            } else if (e.key === 'ArrowLeft') {
              e.preventDefault();
              e.stopPropagation();
              if (!isSame) st.play(nodeId, audioUrl, metaDuration);
              useAudioPlaybackStore.getState().seek(nodeId, Math.max(0, baseTime - 2));
            } else if (e.key === 'Home') {
              e.preventDefault();
              e.stopPropagation();
              if (!isSame) st.play(nodeId, audioUrl, metaDuration);
              useAudioPlaybackStore.getState().seek(nodeId, 0);
            } else if (e.key === 'End') {
              e.preventDefault();
              e.stopPropagation();
              if (!isSame) st.play(nodeId, audioUrl, metaDuration);
              useAudioPlaybackStore.getState().seek(nodeId, effDur);
            }
          }}
          className="nodrag nopan flex h-9 flex-1 touch-none items-center justify-between gap-[3px] px-0.5 cursor-pointer select-none"
        >
          {WAVEFORM_BAR_HEIGHTS.map((hPct, idx) => {
            const isPlayed =
              playbackRatio > 0 && idx / WAVEFORM_BAR_HEIGHTS.length <= playbackRatio;
            return (
              <span
                key={idx}
                style={{
                  height: `${hPct}%`,
                  backgroundColor: isPlayed ? 'var(--lm-mod-audio)' : 'var(--lm-fg-faint)',
                }}
                className={`w-[3px] rounded-full transition-colors duration-100 ${
                  isPlayed ? '' : 'opacity-65 dark:opacity-60'
                }`}
              />
            );
          })}
        </div>
      </div>

      {/* Bottom Metadata & Controls Row */}
      <div className="nodrag flex items-center justify-between gap-2 border-t border-line pt-2">
        <span className="tabular-nums text-[11px] text-fg-muted select-none">
          {formatAudioTime(currentTime)} / {formatAudioTime(effectiveDuration)}
        </span>

        <div className="flex items-center gap-1">
          {isBusy ? (
            gracefulLanding ? (
              <span
                title={gracefulLandingMessage}
                className="inline-flex items-center gap-1 rounded-[6px] border border-warn/35 bg-warn/12 px-1.5 py-0.5 text-[11px] font-medium text-amber-800 dark:text-warn"
              >
                <span className="h-1.5 w-1.5 shrink-0 rounded-full bg-warn animate-pulse" />
                <span>收尾落盘中（已停后续）</span>
              </span>
            ) : (
              <span className="tabular-nums text-[11px] font-medium text-accent">
                生成中 {Math.max(8, progress)}%
              </span>
            )
          ) : (
            <>
              <button
                type="button"
                onPointerDown={(e) => e.stopPropagation()}
                onClick={handleToggleMute}
                title={isMuted ? '取消静音' : '静音'}
                aria-label={isMuted ? '取消静音' : '静音'}
                className={`nodrag flex h-6 w-6 items-center justify-center rounded-[6px] transition-colors cursor-pointer ${
                  isMuted ? 'bg-control text-fg' : 'text-fg-muted hover:bg-control hover:text-fg'
                }`}
              >
                {isMuted ? (
                  <VolumeX className="h-3.5 w-3.5" strokeWidth={1.75} />
                ) : (
                  <Volume2 className="h-3.5 w-3.5" strokeWidth={1.75} />
                )}
              </button>

              <button
                type="button"
                onPointerDown={(e) => e.stopPropagation()}
                onClick={handleCyclePlaybackRate}
                title="切换倍速播放"
                className={`nodrag inline-flex h-6 min-w-[34px] items-center justify-center rounded-[6px] border px-1.5 text-[11px] font-medium tabular-nums transition-colors cursor-pointer ${
                  playbackRate !== 1
                    ? 'border-accent/35 bg-accent-soft text-accent'
                    : 'border-line bg-control text-fg-muted hover:border-line-strong hover:text-fg'
                }`}
              >
                {playbackRate}x
              </button>
            </>
          )}
        </div>
      </div>
    </>
  );
});
