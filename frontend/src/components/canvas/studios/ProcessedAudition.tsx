import { TimeInput } from './TimeInput';
import { type RefObject, useLayoutEffect, useRef, useState } from 'react';
import { previewAudioClip, type NodeAudioClipPayload } from '@/api/canvasElements';

export function ProcessedAudition({ nodeId, payload, start, end, duration, onStart, onEnd, sourceRef, busy }: {
  nodeId: string; payload: NodeAudioClipPayload; start: number; end: number; duration: number;
  onStart: (n: number) => void; onEnd: (n: number) => void; sourceRef: RefObject<HTMLAudioElement | null>; busy: boolean;
}) {
  const [sample, setSample] = useState<{ key: string; url: string }>();
  const [expired, setExpired] = useState(false);
  const [error, setError] = useState('');
  const [loading, setLoading] = useState(false);
  const current = useRef<AbortController | null>(null);
  const processedRef = useRef<HTMLAudioElement>(null);
  const key = JSON.stringify([nodeId, payload]);
  const tooLong = Math.round(end * 1000) - Math.round(start * 1000) > 30001;
  const tooShort = end - start < .19999;

  useLayoutEffect(() => {
    const source = sourceRef.current;
    const stopProcessed = () => {
      current.current?.abort();
      setLoading(false);
      processedRef.current?.pause();
    };
    source?.addEventListener('play', stopProcessed);
    return () => source?.removeEventListener('play', stopProcessed);
  }, [sourceRef]);

  useLayoutEffect(() => {
    setError('');
    setLoading(false);
    return () => { current.current?.abort(); current.current = null; };
  }, [key]);
  useLayoutEffect(() => {
    if (!sample) return;
    const audio = processedRef.current;
    if (key !== sample.key) {
      setSample(undefined);
      setExpired(true);
      return;
    }
    return () => {
      audio?.pause();
      URL.revokeObjectURL(sample.url);
    };
  }, [sample, key]);

  const listen = async () => {
    if (busy || loading || tooShort || tooLong) return;
    current.current?.abort();
    const ctrl = current.current = new AbortController();
    sourceRef.current?.pause();
    setSample(undefined);
    setExpired(false);
    setError('');
    setLoading(true);
    try {
      const audio = await previewAudioClip(nodeId, payload, ctrl.signal);
      if (!ctrl.signal.aborted) setSample({ key, url: URL.createObjectURL(audio) });
    } catch (err) {
      if (!ctrl.signal.aborted) setError(err instanceof Error ? err.message : '试听失败');
    } finally {
      if (!ctrl.signal.aborted) setLoading(false);
    }
  };

  return <fieldset disabled={busy} className="min-w-0 space-y-2 text-caption leading-relaxed text-[#b8becd]">
    <div className="flex flex-wrap items-center gap-2">
      <TimeInput name="入点" value={start} min={0} max={Math.max(0, end - .2)} set={onStart} />
      <TimeInput name="出点" value={end} min={Math.min(start + .2, duration)} max={duration} set={onEnd} />
      <button type="button" onClick={listen} disabled={loading || tooLong || tooShort}
        className="min-h-8 rounded-lg border border-white/25 bg-white/10 px-2.5 font-medium text-white disabled:text-white/70">
        {loading ? '处理中…' : '试听成品'}
      </button>
    </div>
    <p>选段仅含变速。成品含全部导出效果，选段限 30 秒，不入库。</p>
    <div role="status" className="empty:hidden">
      {tooLong ? '请将选段缩至 30 秒以内再试听成品。' : tooShort ? '选段需至少 0.2 秒。' :
        expired ? '参数已变，旧试听已失效。' : loading ? '正在处理试听…' : ''}
    </div>
    {error && <p role="alert" className="break-words text-[#ff9299]">{error}</p>}
    {sample?.key === key && <audio ref={processedRef} className="h-10 w-full" aria-label="成品试听结果"
      src={sample.url} controls autoPlay onPlay={() => sourceRef.current?.pause()}
      onError={() => { setError('无法播放试听，请重试。'); setSample(undefined); }} />}
  </fieldset>;
}
