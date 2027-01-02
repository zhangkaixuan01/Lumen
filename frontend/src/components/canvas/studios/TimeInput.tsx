import { useId, useState } from 'react';
import { useCopy } from '@/lib/localeText';
import { useEscapeLayer } from '@/hooks/useEscapeLayer';
import { LAYERS } from '@/lib/layers';

export function TimeInput({ name, value, min, max, set }: {
  name: string; value: number; min: number; max: number; set: (v: number) => void;
}) {
  const hintId = useId();
  const copy = useCopy();
  const unit = copy('秒', '秒', ' s');
  const keys = copy('方向键调 0.01 秒，按住 Shift 调 1 秒', '方向鍵調 0.01 秒，按住 Shift 調 1 秒',
    'Arrow keys adjust by 0.01 s. Hold Shift to adjust by 1 s.');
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
    <input title={keys} aria-describedby={hintId} aria-label={name + unit} type="number" inputMode="decimal" min={min} max={max} step={0.01}
      value={draft ?? Number(value.toFixed(3))} onChange={(e) => setDraft(e.target.value)}
      onBlur={commit} onKeyDown={(e) => {
        e.stopPropagation();
        if (e.nativeEvent.isComposing || e.nativeEvent.keyCode === 229) return;
        if (e.key === 'Enter') e.currentTarget.blur();
        const increase = e.key === 'ArrowRight' || e.key === 'ArrowUp';
        if (increase || e.key === 'ArrowLeft' || e.key === 'ArrowDown') {
          e.preventDefault();
          const step = e.shiftKey ? 1 : 0.01;
          setDraft(null);
          const from = draft?.trim() && Number.isFinite(Number(draft)) ? Number(draft) : value;
          set(Math.min(max, Math.max(min, Number((from + (increase ? step : -step)).toFixed(3)))));
        }
      }}
      className="min-h-8 w-20 rounded-md border border-line bg-panel p-1 tabular-nums text-fg [color-scheme:normal]" />{unit}
  </label>;
}
