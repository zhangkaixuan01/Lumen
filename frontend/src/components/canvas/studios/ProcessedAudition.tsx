import { type RefObject, useId, useEffect, useRef, useState } from 'react';
import { previewAudioClip, type NodeAudioClipPayload } from '@/api/canvasElements';

function TimeInput({ name, value, min, max, set }: {
  name: string; value: number; min: number; max: number; set: (v: number) => void;
}) {
  const hintId = useId();
  const keys = '← → 微调 0.01 秒，按住 Shift 调整 1 秒';
  const [draft, setDraft] = useState<string | null>(null);
  const commit = () => {
    const n = Number(draft);
    if (draft?.trim() && Number.isFinite(n)) set(Math.max(min, Math.min(n, max)));
    setDraft(null);
  };
  return <label className="flex items-center gap-1">{name}
    <span id={hintId} className="sr-only">{keys}</span>
    <input title={keys} aria-describedby={hintId} aria-label={name + '秒'} type="number" min={min} max={max} step={0.01}
      value={draft ?? Number(value.toFixed(3))} onChange={(e) => setDraft(e.target.value)}
      onBlur={commit} onKeyDown={(e) => {
        e.stopPropagation();
        if (e.nativeEvent.isComposing || e.nativeEvent.keyCode === 229) return;
        if (e.key === 'Enter') e.currentTarget.blur();
        if (e.key === 'Escape') setDraft(null);
        if (e.key === 'ArrowLeft' || e.key === 'ArrowRight') {
          e.preventDefault();
          const step = e.shiftKey ? 1 : 0.01;
          setDraft(null);
          set(Math.min(max, Math.max(min, value + (e.key === 'ArrowRight' ? step : -step))));
        }
      }}
      className="w-20 rounded border border-line bg-control p-1 tabular-nums text-fg" />秒
  </label>;
}

export function ProcessedAudition({ nodeId, payload, start, end, duration, onStart, onEnd, sourceRef, busy }: {
  nodeId: string; payload: NodeAudioClipPayload; start: number; end: number; duration: number;
  onStart: (n: number) => void; onEnd: (n: number) => void; sourceRef: RefObject<HTMLAudioElement | null>; busy: boolean;
}) {
  const [url, setUrl] = useState('');
  const [error, setError] = useState('');
  const [loading, setLoading] = useState(false);
  const current = useRef<AbortController | null>(null);
  const processedRef = useRef<HTMLAudioElement>(null);
  const key = JSON.stringify([nodeId, payload]);
  useEffect(() => {
    const source = sourceRef.current;
    const stopProcessed = () => {
      current.current?.abort();
      setLoading(false);
      processedRef.current?.pause();
    };
    source?.addEventListener('play', stopProcessed);
    return () => source?.removeEventListener('play', stopProcessed);
  }, [sourceRef]);
  useEffect(() => {
    setUrl(''); setError(''); setLoading(false);
    return () => { current.current?.abort(); current.current = null; };
  }, [key]);
  useEffect(() => () => { if (url) URL.revokeObjectURL(url); }, [url]);
  const listen = async () => {
    current.current?.abort();
    const ctrl = current.current = new AbortController();
    sourceRef.current?.pause(); processedRef.current?.pause(); setError(''); setLoading(true);
    try {
      const audio = await previewAudioClip(nodeId, payload, ctrl.signal);
      if (!ctrl.signal.aborted) setUrl(URL.createObjectURL(audio));
    } catch (err) {
      if (!ctrl.signal.aborted) setError(err instanceof Error ? err.message : '试听失败');
    } finally {
      if (!ctrl.signal.aborted) setLoading(false);
    }
  };
  return <fieldset disabled={busy} className="min-w-0 space-y-2 text-[12px] leading-relaxed text-[#b8becd]">
    <div className="flex flex-wrap items-center gap-2">
      <TimeInput name="起点" value={start} min={0} max={end - .2} set={onStart} />
      <TimeInput name="终点" value={end} min={start + .2} max={duration} set={onEnd} />
      <button type="button" onClick={listen} disabled={loading || end - start > 30.001 || end - start < .19999}
        className="rounded-md border border-white/25 bg-white/10 px-2 py-1 text-white disabled:text-white/65">
        {loading ? '处理中…' : '成品试听'}
      </button>
    </div>
    <p>选段试听含变速。成品试听含全部导出效果，限 30 秒，不入库。</p>
    {error && <p role="alert" className="break-words text-[#ff9299]">{error}</p>}
    {url && <audio ref={processedRef} className="h-9 w-full" aria-label="成品试听结果" src={url} controls autoPlay onPlay={() => sourceRef.current?.pause()} />}
  </fieldset>;
}
