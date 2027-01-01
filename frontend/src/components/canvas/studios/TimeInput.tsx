import { useId, useState } from 'react';
import { useEscapeLayer } from '@/hooks/useEscapeLayer';
import { LAYERS } from '@/lib/layers';

export function TimeInput({ name, value, min, max, set }: {
  name: string; value: number; min: number; max: number; set: (v: number) => void;
}) {
  const hintId = useId();
  const keys = '方向键调 0.01 秒，按住 Shift 调 1 秒';
  const [draft, setDraft] = useState<string | null>(null);
  // The global Escape handler runs in capture, before the input's keydown.
  useEscapeLayer(draft !== null, () => setDraft(null), LAYERS.STUDIO + 1);
  const commit = () => {
    const n = Number(draft);
    if (draft?.trim() && Number.isFinite(n)) set(Math.max(min, Math.min(n, max)));
    setDraft(null);
  };
  return <label className="flex items-center gap-1">{name}
    <span id={hintId} className="sr-only">{keys}</span>
    <input title={keys} aria-describedby={hintId} aria-label={name + '秒'} type="number" inputMode="decimal" min={min} max={max} step={0.01}
      value={draft ?? Number(value.toFixed(3))} onChange={(e) => setDraft(e.target.value)}
      onBlur={commit} onKeyDown={(e) => {
        e.stopPropagation();
        if (e.nativeEvent.isComposing || e.nativeEvent.keyCode === 229) return;
        if (e.key === 'Enter') e.currentTarget.blur();
        if (e.key === 'ArrowLeft' || e.key === 'ArrowRight') {
          e.preventDefault();
          const step = e.shiftKey ? 1 : 0.01;
          setDraft(null);
          const from = draft?.trim() && Number.isFinite(Number(draft)) ? Number(draft) : value;
          set(Math.min(max, Math.max(min, from + (e.key === 'ArrowRight' ? step : -step))));
        }
      }}
      className="min-h-8 w-20 rounded-md border border-line bg-panel p-1 tabular-nums text-fg [color-scheme:normal]" />秒
  </label>;
}
