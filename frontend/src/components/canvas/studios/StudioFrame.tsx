import { useEffect, useId, useLayoutEffect, useRef, useState, type ReactNode } from 'react';
import { Check, ChevronDown, Image as ImageIcon, Music, Video, X } from 'lucide-react';
import { Badge, Dialog, IconButton, SegmentedControl, type SegmentedOption } from '@/components/ui';
import { LAYERS } from '@/lib/layers';
import { useCopy } from '@/lib/localeText';
import { currentVersion, duplicateLabel } from '@/lib/nodeIdentity';
import { useCanvasStore } from '@/store/useCanvasStore';
import type { LumenMediaNode } from '@/types/canvas';

type StudioProps<T extends string> = {
  node: LumenMediaNode;
  spec?: string;
  retryFile?: () => void;
  suspended: boolean;
  label: string;
  closeLabel: string;
  onClose: () => void;
  closeDisabled?: boolean;
  tools: readonly SegmentedOption<T>[];
  value: T;
  onChange: (value: T) => void;
  busy: boolean;
  className: string;
  children: ReactNode;
};

// The measured tab strip stays mounted but inert while the picker is visible.
// Switching presentations never remounts the media element or editing surface.
export function StudioFrame<T extends string>({ node, spec, retryFile, suspended, label, closeLabel, onClose, closeDisabled,
  tools, value, onChange, busy, className, children }: StudioProps<T>) {
  const panelId = useId();
  const copy = useCopy();
  const suffix = useCanvasStore(s => duplicateLabel(s.nodes, node.id, copy));
  const version = currentVersion(node);
  const title = node.data.title || copy('未命名', '未命名', 'Untitled');
  const Icon = node.data.modality === 'video' ? Video : node.data.modality === 'audio' ? Music : ImageIcon;
  const current = tools.find(t => t.value === value)!;
  const [choosing, setChoosing] = useState(false);
  const [compact, setCompact] = useState(false);
  const slot = useRef<HTMLDivElement>(null);
  const strip = useRef<HTMLDivElement>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const transfer = useRef(false);
  const wasSuspended = useRef(suspended);
  useLayoutEffect(() => {
    if (suspended) setChoosing(false);
  }, [suspended]);
  const all = copy('全部工具', '全部工具', 'All tools');

  // Measure after the parent dialog places initial focus, so the first compact
  // layout can transfer it from the selected tab to the picker.
  useEffect(() => {
    const box = slot.current!, tabs = strip.current!;
    const measure = () => {
      if (!box.clientWidth || !tabs.offsetWidth) return;
      const small = tabs.offsetWidth > box.clientWidth;
      if (small !== compact) {
        transfer.current = box.contains(document.activeElement) || choosing;
        setCompact(small);
        setChoosing(false);
      }
    };
    measure();
    if (typeof ResizeObserver === 'undefined') {
      window.addEventListener('resize', measure);
      return () => window.removeEventListener('resize', measure);
    }
    const observer = new ResizeObserver(measure);
    observer.observe(box);
    observer.observe(tabs);
    return () => observer.disconnect();
  }, [compact, choosing]);
  useLayoutEffect(() => {
    const resumed = wasSuspended.current && !suspended;
    wasSuspended.current = suspended;
    if (!transfer.current && !resumed) return;
    transfer.current = false;
    if (suspended) return;
    (compact ? trigger.current : strip.current?.querySelector<HTMLElement>('[aria-selected=true]'))?.focus({ preventScroll: true });
  }, [compact, suspended]);

  return <>
    <header data-studio-toolbar className="lm-studio-head border-b border-line">
      <div className="flex min-w-0 items-center gap-x-1.5 gap-y-0.5 text-label">
        <Icon aria-hidden className="h-4 w-4 shrink-0 text-fg-muted" />
        <span className="flex min-w-0 flex-1 items-baseline font-semibold" title={title + suffix}>
          <span className="truncate">{title}</span>
          {suffix && <span className="shrink-0 text-caption">{suffix}</span>}
          {version != null && <span className="ml-1 shrink-0 text-caption tabular-nums text-fg-muted">v{version}</span>}
        </span>
        {spec && <Badge className="tabular-nums">{spec}</Badge>}
      </div>
      <div ref={slot} className="lm-studio-tools relative flex min-w-0 items-center justify-center">
        <div ref={strip} inert={compact} aria-hidden={compact || undefined}
          className={'flex w-max shrink-0 ' + (compact ? 'invisible absolute left-0' : '')}>
          <SegmentedControl ariaLabel={label} panelId={compact ? undefined : panelId} size="sm"
            options={tools} value={value} onChange={v => { if (!busy) onChange(v); }} />
        </div>
        {compact && <button ref={trigger} type="button" id={panelId + '-' + value} disabled={busy}
          className="lm-action flex min-h-9 w-full items-center justify-between gap-1 rounded-[10px] bg-control px-3 text-label text-fg"
          aria-haspopup="dialog" aria-expanded={choosing} onClick={() => setChoosing(true)}>
          <span className="flex min-w-0 items-center gap-1.5 text-left font-semibold">{current.icon}{current.label}</span>
          <span className="flex shrink-0 items-center gap-1 text-accent">{all}<ChevronDown className="h-3 w-3" /></span>
        </button>}
      </div>
      <IconButton disabled={closeDisabled} onClick={onClose} aria-label={closeLabel}
        className="lm-dismiss col-start-2 row-start-1 justify-self-end">
        <X className="h-4 w-4" />
      </IconButton>
    </header>
    {retryFile && <div role="alert" className="flex shrink-0 items-center justify-between gap-2 bg-elevated px-4 py-1 text-caption text-fg">
      源文件无法预览，请检查文件或访问权限。
      <button type="button" className="min-h-8 shrink-0 text-accent" onClick={retryFile}>重新加载</button>
    </div>}
    <div id={panelId} role={compact ? 'region' : 'tabpanel'}
      aria-labelledby={panelId + '-' + value} className={className}>{children}</div>
    {!suspended && choosing && <Dialog open onClose={() => setChoosing(false)} title={all}
      escapePriority={LAYERS.STUDIO + 1} zIndex={LAYERS.STUDIO + 1} maxWidthClass="max-w-[360px]" bodyClassName="p-2">
      <div className="space-y-0.5" onKeyDown={event => {
        if (event.nativeEvent.isComposing || event.altKey || event.metaKey || event.ctrlKey) return;
        const items = Array.from(event.currentTarget.querySelectorAll<HTMLButtonElement>('button:enabled'));
        const i = items.indexOf(event.target as HTMLButtonElement);
        if (i < 0) return;
        const next = event.key === 'Home' ? 0 : event.key === 'End' ? items.length - 1
          : ['ArrowDown', 'ArrowRight'].includes(event.key) ? i + 1
            : ['ArrowUp', 'ArrowLeft'].includes(event.key) ? i - 1 : null;
        if (next === null) return;
        event.preventDefault();
        event.stopPropagation();
        items[(next + items.length) % items.length].focus();
      }}>
        {[current, ...tools.filter(t => t !== current)].map(t => (
          <button type="button" key={t.value} aria-pressed={t === current} title={t.title}
            data-dialog-initial={t === current || undefined} disabled={busy || t.disabled}
            className="flex min-h-[44px] w-full items-center gap-2 rounded-[9px] px-3 text-body text-fg hover:bg-hover aria-pressed:bg-chosen aria-pressed:text-accent"
            onClick={() => { setChoosing(false); if (t !== current) onChange(t.value); }}>
            {t.icon}{t.label}{t === current && <Check className="ml-auto h-4 w-4" />}
          </button>
        ))}
      </div>
    </Dialog>}
  </>;
}
