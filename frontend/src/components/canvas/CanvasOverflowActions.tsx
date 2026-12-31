import { type ReactNode, useEffect, useRef, useState } from 'react';
import { MoreHorizontal } from 'lucide-react';
import { useEscapeLayer } from '@/hooks/useEscapeLayer';
import { LAYERS } from '@/lib/layers';

/** Keep a single set of keyboard-accessible controls. Collapse by actual stage width, not window width. */
export function CanvasOverflowActions({
  side, children,
}: { side: 'top' | 'bottom'; children: ReactNode }) {
  const [open, setOpen] = useState(false);
  const root = useRef<HTMLDivElement>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const top = side === 'top';
  const label = top ? '更多画布操作' : '更多视图操作';

  useEscapeLayer(open, () => {
    setOpen(false);
    trigger.current?.focus();
    return true;
  }, LAYERS.CANVAS_CHROME);

  useEffect(() => {
    if (!open) return;
    const outside = (event: PointerEvent) => {
      if (!root.current?.contains(event.target as Node)) setOpen(false);
    };
    const observer = typeof ResizeObserver !== 'undefined'
      ? new ResizeObserver(() => {
          if (trigger.current && !trigger.current.offsetWidth) setOpen(false);
        })
      : null;
    if (trigger.current) observer?.observe(trigger.current);
    window.addEventListener('pointerdown', outside, true);
    return () => {
      observer?.disconnect();
      window.removeEventListener('pointerdown', outside, true);
    };
  }, [open]);

  return (
    <div className="contents" ref={root}>
      <button
        ref={trigger}
        data-canvas-more={top || undefined}
        type="button"
        title={label}
        aria-label={label}
        aria-expanded={open}
        onClick={() => setOpen((v) => !v)}
        className={`inline-flex h-7 w-7 shrink-0 items-center justify-center rounded-full text-fg-muted hover:bg-hover cursor-pointer ${
          top ? '@[820px]/stage:hidden' : '@[396px]/stage:hidden'
        }`}
      >
        <MoreHorizontal className="h-4 w-4" />
      </button>
      <div
        className={`absolute right-0 flex-wrap items-center justify-end gap-1 rounded-[14px] border border-line-strong bg-elevated p-2 shadow-lm-md ${
          top
            ? 'top-full mt-2 w-[min(340px,calc(var(--lumen-stage-w,100vw)-24px))] @[820px]/stage:contents'
            : 'bottom-full mb-2 w-[min(180px,calc(var(--lumen-stage-w,100vw)-24px))] @[396px]/stage:contents'
        } ${open ? 'flex' : 'hidden'}`}
      >
        {children}
      </div>
    </div>
  );
}
