import { type ReactNode, useId, useRef } from 'react';
import { createPortal } from 'react-dom';
import { X } from 'lucide-react';
import { IconButton } from '@/components/ui/Button';
import { useEscapeLayer } from '@/hooks/useEscapeLayer';
import { usePresence } from '@/hooks/usePresence';
import { LAYERS } from '@/lib/layers';

export interface DialogProps {
  open: boolean;
  onClose: () => void;
  title?: ReactNode;
  subtitle?: ReactNode;
  headerRight?: ReactNode;
  footer?: ReactNode;
  maxWidthClass?: string;
  panelClassName?: string;
  bodyClassName?: string;
  zIndex?: number;
  escapePriority?: number;
  disableClose?: boolean;
  dataConfirmDialog?: boolean;
  hideHeader?: boolean;
  children: ReactNode;
}

export function Dialog({
  open,
  onClose,
  title,
  subtitle,
  headerRight,
  footer,
  maxWidthClass = 'max-w-[520px]',
  panelClassName = '',
  bodyClassName = 'p-5',
  zIndex = LAYERS.MODAL,
  escapePriority = zIndex,
  disableClose = false,
  dataConfirmDialog = false,
  hideHeader = false,
  children,
}: DialogProps) {
  const { mounted, active } = usePresence(open, 200);
  const backdropPointerDownRef = useRef(false);
  const titleId = useId();
  const hasVisibleTitle = !hideHeader && Boolean(title);

  useEscapeLayer(
    open,
    () => {
      if (disableClose) return true;
      onClose();
      return true;
    },
    escapePriority,
  );

  if (!mounted || typeof document === 'undefined') return null;

  return createPortal(
    <div
      role="dialog"
      aria-modal="true"
      aria-labelledby={hasVisibleTitle ? titleId : undefined}
      data-confirm-dialog={dataConfirmDialog ? 'true' : undefined}
      style={{ zIndex }}
      onKeyDown={(e) => {
        if (e.key !== 'Escape') e.stopPropagation();
      }}
      onPointerDown={(e) => {
        backdropPointerDownRef.current = e.target === e.currentTarget;
      }}
      onPointerUp={(e) => {
        if (e.target !== e.currentTarget) backdropPointerDownRef.current = false;
      }}
      onClick={(e) => {
        const shouldClose =
          e.target === e.currentTarget && backdropPointerDownRef.current && !disableClose;
        backdropPointerDownRef.current = false;
        if (shouldClose) onClose();
      }}
      className={`fixed inset-0 flex items-center justify-center p-4 transition-opacity duration-180 ${
        active ? 'bg-scrim opacity-100 backdrop-blur-[2px]' : 'pointer-events-none opacity-0'
      }`}
    >
      <div
        onClick={(e) => e.stopPropagation()}
        className={`flex max-h-[calc(100dvh-32px)] w-full flex-col overflow-hidden rounded-[16px] border border-line-strong bg-shell text-fg shadow-lm-lg transition-[opacity,transform] duration-200 ease-[cubic-bezier(0.2,0.8,0.2,1)] ${maxWidthClass} ${
          active ? 'scale-100 opacity-100' : 'scale-[0.98] opacity-0'
        } ${panelClassName}`}
      >
        {!hideHeader && (title || subtitle || headerRight) && (
          <div className="flex shrink-0 items-center justify-between gap-4 border-b border-line px-5 py-3.5">
            <div className="min-w-0">
              {title && (
                <div id={titleId} className="truncate text-[16px] font-semibold text-fg">
                  {title}
                </div>
              )}
              {subtitle && <div className="mt-0.5 text-[12px] text-fg-muted">{subtitle}</div>}
            </div>
            <div className="flex shrink-0 items-center gap-2">
              {headerRight}
              {!disableClose && (
                <IconButton onClick={onClose} aria-label="Close">
                  <X className="h-4 w-4" />
                </IconButton>
              )}
            </div>
          </div>
        )}

        <div className={`min-h-0 flex-1 overflow-y-auto ${bodyClassName}`}>{children}</div>

        {footer && (
          <div className="flex shrink-0 items-center justify-end gap-2 border-t border-line px-5 py-3.5">
            {footer}
          </div>
        )}
      </div>
    </div>,
    document.body,
  );
}
