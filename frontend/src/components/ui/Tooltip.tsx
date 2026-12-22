import {
  type CSSProperties,
  type MouseEvent,
  type PointerEvent,
  type ReactElement,
  type ReactNode,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
} from 'react';
import { createPortal } from 'react-dom';
import { CircleHelp } from 'lucide-react';
import { LAYERS } from '@/lib/layers';

let lastTooltipClosedAt = 0;

export interface TooltipProps {
  label: ReactNode;
  shortcut?: string;
  side?: 'top' | 'bottom' | 'left' | 'right';
  disabled?: boolean;
  maxWidthClass?: string;
  wrapperClassName?: string;
  toggleOnClick?: boolean;
  children: ReactElement;
}

export function Tooltip({
  label,
  shortcut,
  side = 'top',
  disabled = false,
  maxWidthClass = 'max-w-[min(300px,calc(100vw-24px))]',
  wrapperClassName = '',
  toggleOnClick = false,
  children,
}: TooltipProps) {
  const wrapRef = useRef<HTMLSpanElement | null>(null);
  const tipRef = useRef<HTMLDivElement | null>(null);
  const timerRef = useRef<number | null>(null);
  const [open, setOpen] = useState(false);
  const [pinnedByClick, setPinnedByClick] = useState(false);
  const [pos, setPos] = useState<CSSProperties>({ left: 12, top: 12 });

  const clearTimer = () => {
    if (timerRef.current !== null) {
      window.clearTimeout(timerRef.current);
      timerRef.current = null;
    }
  };

  useLayoutEffect(() => {
    if (!open || typeof window === 'undefined') return;
    const wrapEl = wrapRef.current;
    const tipEl = tipRef.current;
    if (!wrapEl || !tipEl) return;

    const MARGIN = 12;
    const GAP = 7;
    const vw = window.innerWidth;
    const vh = window.innerHeight;
    const rect = wrapEl.getBoundingClientRect();
    const tipRect = tipEl.getBoundingClientRect();
    const width = tipRect.width;
    const height = tipRect.height;

    let effectiveSide = side;
    if (
      side === 'top' &&
      rect.top - GAP - height < MARGIN &&
      (rect.bottom + GAP + height <= vh - MARGIN || vh - rect.bottom > rect.top)
    ) {
      effectiveSide = 'bottom';
    } else if (
      side === 'bottom' &&
      rect.bottom + GAP + height > vh - MARGIN &&
      (rect.top - GAP - height >= MARGIN || rect.top > vh - rect.bottom)
    ) {
      effectiveSide = 'top';
    } else if (
      side === 'left' &&
      rect.left - GAP - width < MARGIN &&
      (rect.right + GAP + width <= vw - MARGIN || vw - rect.right > rect.left)
    ) {
      effectiveSide = 'right';
    } else if (
      side === 'right' &&
      rect.right + GAP + width > vw - MARGIN &&
      (rect.left - GAP - width >= MARGIN || rect.left > vw - rect.right)
    ) {
      effectiveSide = 'left';
    }

    let rawLeft = 0;
    let rawTop = 0;
    if (effectiveSide === 'right') {
      rawLeft = rect.right + GAP;
      rawTop = rect.top + rect.height / 2 - height / 2;
    } else if (effectiveSide === 'left') {
      rawLeft = rect.left - GAP - width;
      rawTop = rect.top + rect.height / 2 - height / 2;
    } else if (effectiveSide === 'bottom') {
      rawLeft = rect.left + rect.width / 2 - width / 2;
      rawTop = rect.bottom + GAP;
    } else {
      rawLeft = rect.left + rect.width / 2 - width / 2;
      rawTop = rect.top - GAP - height;
    }

    const maxLeft = Math.max(MARGIN, vw - width - MARGIN);
    const maxTop = Math.max(MARGIN, vh - height - MARGIN);
    const left = Math.round(Math.min(Math.max(MARGIN, rawLeft), maxLeft));
    const top = Math.round(Math.min(Math.max(MARGIN, rawTop), maxTop));

    setPos({ left, top });
  }, [open, pinnedByClick, label, shortcut, side, maxWidthClass]);

  const handleEnter = () => {
    if (disabled || !label) return;
    clearTimer();
    if (open) return;
    const warm = Date.now() - lastTooltipClosedAt < 320;
    timerRef.current = window.setTimeout(
      () => {
        setPos({ left: 12, top: 12 });
        setOpen(true);
      },
      warm ? 30 : 380,
    );
  };

  const handleLeave = () => {
    clearTimer();
    if (pinnedByClick) return;
    if (open) {
      lastTooltipClosedAt = Date.now();
      setOpen(false);
    }
  };

  const handlePointerDown = (_e: PointerEvent<HTMLSpanElement>) => {
    if (toggleOnClick) return;
    clearTimer();
    setPinnedByClick(false);
    if (open) {
      lastTooltipClosedAt = Date.now();
      setOpen(false);
    }
  };

  const handleClickCapture = (_e: MouseEvent<HTMLSpanElement>) => {
    if (!toggleOnClick || disabled || !label) return;
    clearTimer();
    if (open && pinnedByClick) {
      setPinnedByClick(false);
      lastTooltipClosedAt = Date.now();
      setOpen(false);
    } else {
      if (!open) {
        setPos({ left: 12, top: 12 });
      }
      setPinnedByClick(true);
      setOpen(true);
    }
  };

  useEffect(() => {
    if (disabled || !label) {
      clearTimer();
      setPinnedByClick(false);
      setOpen(false);
    }
  }, [disabled, label]);

  useEffect(() => {
    if (!open || typeof window === 'undefined') return;
    const dismiss = () => {
      clearTimer();
      setPinnedByClick(false);
      lastTooltipClosedAt = Date.now();
      setOpen(false);
    };
    const onDocPointerDown = (ev: globalThis.PointerEvent) => {
      if (wrapRef.current && ev.target instanceof Node && wrapRef.current.contains(ev.target)) {
        return;
      }
      dismiss();
    };
    window.addEventListener('scroll', dismiss, true);
    window.addEventListener('resize', dismiss);
    window.addEventListener('keydown', dismiss, true);
    document.addEventListener('pointerdown', onDocPointerDown, true);
    return () => {
      window.removeEventListener('scroll', dismiss, true);
      window.removeEventListener('resize', dismiss);
      window.removeEventListener('keydown', dismiss, true);
      document.removeEventListener('pointerdown', onDocPointerDown, true);
    };
  }, [open]);

  useEffect(() => () => clearTimer(), []);

  return (
    <span
      ref={wrapRef}
      onMouseEnter={handleEnter}
      onMouseLeave={handleLeave}
      onFocus={handleEnter}
      onBlur={() => {
        if (!pinnedByClick) handleLeave();
      }}
      onPointerDown={handlePointerDown}
      onClickCapture={handleClickCapture}
      className={`inline-flex ${wrapperClassName}`.trim()}
    >
      {children}
      {open &&
        typeof document !== 'undefined' &&
        createPortal(
          <div
            ref={tipRef}
            role="tooltip"
            style={{ ...pos, zIndex: LAYERS.TOAST - 5 }}
            className={`pointer-events-none fixed inline-flex w-max ${maxWidthClass} items-center gap-1.5 rounded-[8px] border border-line-strong bg-elevated px-2.5 py-1.5 text-[12px] font-normal text-fg shadow-lm-md`}
          >
            <div className="min-w-0 whitespace-normal break-words leading-snug">{label}</div>
            {shortcut && (
              <kbd className="shrink-0 rounded-[4px] border border-line bg-control px-1 py-0.5 font-mono text-[10px] leading-none text-fg-faint">
                {shortcut}
              </kbd>
            )}
          </div>,
          document.body,
        )}
    </span>
  );
}

export interface HelpTipProps {
  label: ReactNode;
  ariaLabel?: string;
  side?: 'top' | 'bottom' | 'left' | 'right';
  maxWidthClass?: string;
  className?: string;
}

export function HelpTip({
  label,
  ariaLabel = '查看说明',
  side = 'top',
  maxWidthClass,
  className = '',
}: HelpTipProps) {
  return (
    <Tooltip label={label} side={side} maxWidthClass={maxWidthClass} toggleOnClick>
      <button
        type="button"
        aria-label={ariaLabel}
        onClick={(e) => {
          e.preventDefault();
          e.stopPropagation();
        }}
        className={`inline-flex shrink-0 items-center justify-center rounded-full text-fg-faint transition-colors hover:text-fg-muted focus-visible:ring-2 focus-visible:ring-accent-ring focus-visible:outline-none cursor-help ${className}`.trim()}
      >
        <CircleHelp className="h-3.5 w-3.5" />
      </button>
    </Tooltip>
  );
}
