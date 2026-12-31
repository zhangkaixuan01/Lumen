import { useEffect, useLayoutEffect, useRef, useState } from 'react';
import { useEscapeLayer } from '@/hooks/useEscapeLayer';
import { LAYERS } from '@/lib/layers';
import { useCopy } from '@/lib/localeText';
import {
  flushPersistPanelWidths, getDefaultReceptionWidth, getDefaultSidebarWidth,
  RECEPTION_COLLAPSE_AT, RECEPTION_MAX_WIDTH, RECEPTION_MIN_WIDTH,
  SIDEBAR_COLLAPSE_AT, SIDEBAR_MAX_WIDTH, SIDEBAR_MIN_WIDTH,
} from '@/store/runtimePanels';

interface Props {
  side: 'sidebar' | 'reception';
  width: number;
  available: number;
  resize: (width: number) => void;
  collapse: () => void;
  onDrag: (active: boolean, closing: boolean) => void;
}

export function PanelSplitter({ side, width, available, resize, collapse, onDrag }: Props) {
  const copy = useCopy();
  const left = side === 'sidebar';
  const name = left ? copy('侧边栏宽度', '側邊欄寬度', 'Sidebar width')
    : copy('Agent 面板宽度', 'Agent 面板寬度', 'Agent panel width');
  const min = left ? SIDEBAR_MIN_WIDTH : RECEPTION_MIN_WIDTH;
  const max = Math.max(min, Math.min(available, left ? SIDEBAR_MAX_WIDTH : RECEPTION_MAX_WIDTH));
  const defaultWidth = left ? getDefaultSidebarWidth() : getDefaultReceptionWidth();
  const set = (value: number) => resize(Math.max(min, Math.min(max, value)));
  const handle = useRef<HTMLDivElement>(null);
  const options = useRef<HTMLDivElement>(null);
  const start = useRef<{ id: number; x: number; width: number; moved: boolean; closing: boolean; notify: Props['onDrag'] } | null>(null);
  const [open, setOpen] = useState(false);
  const [moving, setMoving] = useState(false);

  const close = () => {
    setOpen(false);
    handle.current?.focus({ preventScroll: true });
  };
  const fold = () => {
    collapse();
    requestAnimationFrame(() => {
      const trigger = document.querySelector<HTMLElement>(left ? '[data-sidebar-toggle]' : '[data-agent-panel-toggle]');
      (trigger?.getClientRects().length ? trigger : document.querySelector<HTMLElement>('[data-canvas-stage]'))?.focus();
    });
  };
  useEscapeLayer(open, () => { close(); return true; }, LAYERS.INLINE_POPOVER);
  useEffect(() => {
    if (!open) return;
    options.current?.querySelector('button')?.focus({ preventScroll: true });
    const outside = (e: PointerEvent) => {
      if (e.target instanceof Node && !options.current?.contains(e.target) && !handle.current?.contains(e.target))
        setOpen(false);
    };
    document.addEventListener('pointerdown', outside);
    return () => document.removeEventListener('pointerdown', outside);
  }, [open]);

  // A breakpoint can remove the captured element before pointerup / lostpointercapture.
  // Clear the parent drag state without overriding the new layout's width limits.
  useLayoutEffect(() => () => {
    const drag = start.current;
    start.current = null;
    if (drag?.moved) drag.notify(false, false);
  }, []);

  const endDrag = (cancel: boolean) => {
    const drag = start.current;
    if (!drag) return;
    start.current = null;
    if (!drag.moved) return;
    setMoving(false);
    drag.notify(false, false);
    if (cancel || drag.closing) set(drag.width);
    if (!cancel && drag.closing) fold();
    flushPersistPanelWidths();
  };

  return (
    <div className="relative w-0 shrink-0" style={{ zIndex: open ? LAYERS.INLINE_POPOVER : LAYERS.DOCK_DRAWER + 1 }}>
      <div
        ref={handle}
        role="separator"
        tabIndex={0}
        aria-label={name}
        aria-orientation="vertical"
        aria-controls={'canvas-' + side}
        aria-valuenow={width}
        aria-valuetext={width + ' px'}
        aria-valuemin={min}
        aria-valuemax={max}
        aria-expanded={open}
        title={copy('拖动调宽，点击选择宽度，双击复位', '拖動調寬，點擊選擇寬度，按兩下重設',
          'Drag to resize, click for widths, double-click to reset')}
        className="group absolute inset-y-0 -left-[5px] flex w-[10px] touch-none cursor-col-resize justify-center outline-none select-none"
        onKeyDown={e => {
          if (e.altKey || e.metaKey || e.ctrlKey || e.nativeEvent.isComposing || e.nativeEvent.keyCode === 229) return;
          const step = (e.shiftKey ? 32 : 8) * (left ? 1 : -1);
          switch (e.key) {
            case 'ArrowLeft': set(width - step); break;
            case 'ArrowRight': set(width + step); break;
            case 'Home': set(min); break;
            case 'End': set(max); break;
            case 'Enter': set(defaultWidth); break;
            case ' ': setOpen(!open); break;
            default: return;
          }
          e.preventDefault();
          e.stopPropagation();
        }}
        onPointerDown={e => {
          if (!e.isPrimary || e.button !== 0) return;
          e.currentTarget.focus({ preventScroll: true });
          e.currentTarget.setPointerCapture(e.pointerId);
          start.current = { id: e.pointerId, x: e.clientX, width, moved: false, closing: false, notify: onDrag };
        }}
        onPointerMove={e => {
          const drag = start.current;
          if (!drag || e.pointerId !== drag.id) return;
          const delta = e.clientX - drag.x;
          if (!drag.moved && Math.abs(delta) < 3) return;
          const next = drag.width + (left ? delta : -delta);
          drag.moved = true;
          drag.closing = next < (left ? SIDEBAR_COLLAPSE_AT : RECEPTION_COLLAPSE_AT);
          setOpen(false);
          setMoving(true);
          drag.notify(true, drag.closing);
          if (!drag.closing) set(next);
        }}
        onPointerUp={e => {
          const drag = start.current;
          if (!drag || e.pointerId !== drag.id) return;
          endDrag(false);
          if (!drag.moved) setOpen(!open);
        }}
        onLostPointerCapture={() => endDrag(true)}
        onPointerCancel={() => endDrag(true)}
        onDoubleClick={() => { set(defaultWidth); close(); }}
      >
        <div className={'h-full w-[2px] group-hover:bg-accent group-focus-visible:bg-accent ' +
          (moving || open ? 'bg-accent' : 'bg-transparent')} />
      </div>
      {open && (
        <div
          ref={options}
          role="group"
          aria-label={name}
          onBlur={e => { if (!e.currentTarget.contains(e.relatedTarget) && e.relatedTarget !== handle.current) setOpen(false); }}
          className={'absolute top-1/2 flex max-h-[90dvh] -translate-y-1/2 flex-col gap-1 overflow-y-auto rounded-xl border border-line bg-elevated p-1.5 text-[13px] whitespace-nowrap shadow-lm-lg ' +
            (left ? 'right-2' : 'left-2')}
        >
          {[
            [copy('最窄', '最窄', 'Narrow'), min],
            [copy('默认', '預設', 'Default'), Math.min(defaultWidth, max)],
            [copy('最宽', '最寬', 'Wide'), max],
          ].map(([label, value]) => (
            <button key={label} type="button" className="rounded-lg px-3 py-2 text-left hover:bg-control"
              onClick={() => { set(Number(value)); close(); }}>{label} · {value} px</button>
          ))}
          <button type="button" className="rounded-lg px-3 py-2 text-left hover:bg-control" onClick={fold}>
            {copy('收起', '收起', 'Collapse')}
          </button>
        </div>
      )}
    </div>
  );
}
