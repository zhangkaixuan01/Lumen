import { useEffect, useState, type RefObject } from 'react';
import { previewSubtitleFrame, type NodeVideoClipPayload } from '@/api/canvasElements';
import { clipSeconds } from './clipRange';

type Position = 'top' | 'bottom';
type Frame = { url: string; seconds: number };

// Both views are halves of one FFmpeg output. Switching views never seeks the player.
function ProofFrame({ payload, nodeId, at, retry, busy }: {
  payload: NodeVideoClipPayload; nodeId: string; at?: number; retry: () => void; busy: boolean;
}) {
  const [frame, setFrame] = useState<Frame>();
  const [error, setError] = useState('');
  const [original, setOriginal] = useState(false);
  const request = JSON.stringify(payload);
  useEffect(() => {
    const controller = new AbortController();
    let url: string | undefined;
    const timer = window.setTimeout(async () => {
      try {
        const result = await previewSubtitleFrame(nodeId, JSON.parse(request), at, controller.signal);
        if (controller.signal.aborted) return;
        url = URL.createObjectURL(result.image);
        setFrame({ url, seconds: result.seconds });
      } catch (e) {
        if (!controller.signal.aborted) setError(e instanceof Error ? e.message : '字幕预览失败');
      }
    }, 360);
    return () => {
      window.clearTimeout(timer);
      controller.abort();
      if (url) URL.revokeObjectURL(url);
    };
  }, [nodeId, request, at]);

  if (error) return <div className="text-caption text-fg-muted" role="status">{error}
    <button type="button" disabled={busy} onClick={retry} className="ml-1 min-h-8 text-accent">重试预览</button>
  </div>;
  if (!frame) return <p role="status" className="py-2 text-caption text-fg-muted">正在预览字幕…</p>;
  return <>
    <div className="mx-auto max-w-full overflow-hidden rounded-lg bg-black">
      <img src={frame.url} className="block h-auto w-[200%] max-w-none"
        style={{ transform: original ? 'none' : 'translateX(-50%)' }}
        onError={() => setError('预览帧无法显示')}
        alt={original ? '同帧原片' : '同帧字幕叠加'} />
    </div>
    <div className="flex items-center gap-1 text-caption">
      <span className="mr-auto text-fg-muted tabular-nums">{clipSeconds(frame.seconds)}s</span>
      {(['原片', '叠加'] as const).map((label, index) =>
        <button key={label} type="button" aria-pressed={index === (original ? 0 : 1)}
          className="min-h-8 rounded-md px-3 text-fg aria-pressed:bg-chosen aria-pressed:text-accent"
          onClick={() => setOriginal(index === 0)}>{label}</button>)}
    </div>
  </>;
}

export function SubtitleProof({ nodeId, payload, video, busy, onPosition }: {
  nodeId: string; payload: NodeVideoClipPayload; video: RefObject<HTMLVideoElement | null>;
  busy: boolean; onPosition: (value: Position) => void;
}) {
  const [at, setAt] = useState<number>();
  const [attempt, setAttempt] = useState(0);
  const [whole, setWhole] = useState(false);
  const request: NodeVideoClipPayload = whole
    ? { ...payload, mode: 'burn_subtitles', start_sec: 0, end_sec: undefined }
    : payload;
  const retry = () => setAttempt(v => v + 1);
  const link = 'min-h-8 text-accent disabled:opacity-50';
  return <div className="space-y-1.5 text-caption text-fg-muted">
    <p>原片已有的文字会保留。</p>
    <div className="flex flex-wrap items-center gap-1">
      <span className="mr-auto">字幕位置</span>
      {(['bottom', 'top'] as const).map(value =>
        <button type="button" key={value} aria-pressed={payload.subtitle_position === value}
          className="min-h-8 rounded-md px-3 text-fg aria-pressed:bg-chosen aria-pressed:text-accent"
          disabled={busy} onClick={() => onPosition(value)}>{value === 'top' ? '顶部' : '底部'}</button>)}
    </div>
    <ProofFrame key={JSON.stringify([nodeId, request, at, attempt])} payload={request} nodeId={nodeId}
      at={at} retry={retry} busy={busy} />
    <div className="flex flex-wrap justify-between gap-1">
      <button className={link} type="button" disabled={busy} onClick={() => { setAt(undefined); retry(); }}>首条字幕</button>
      <button className={link} type="button" disabled={busy} onClick={() => {
        video.current?.pause();
        setAt(video.current?.currentTime ?? 0);
        retry();
      }}>预览当前帧</button>
      {Boolean(payload.start_sec || payload.end_sec) &&
        <button className={link} type="button" disabled={busy} aria-pressed={whole}
          onClick={() => { setWhole(!whole); setAt(undefined); }}>{whole ? '预览范围 · 全片' : '预览范围 · 选段'}</button>}
    </div>
  </div>;
}
