import { createPortal } from 'react-dom';
import { AlertTriangle, CheckCircle2, Info, X } from 'lucide-react';
import { useI18n } from '@/lib/i18n';
import { LAYERS } from '@/lib/layers';
import { useRuntimeStore } from '@/store/useRuntimeStore';

export function GlobalToast() {
  const toastMessage = useRuntimeStore((s) => s.toastMessage);
  const clearToast = useRuntimeStore((s) => s.clearToast);
  const { t } = useI18n();

  if (!toastMessage || typeof document === 'undefined') return null;

  const kind = toastMessage.kind ?? 'info';
  const Icon =
    kind === 'success' ? CheckCircle2 : kind === 'warning' ? AlertTriangle : Info;
  const iconCls =
    kind === 'success'
      ? 'text-ok'
      : kind === 'warning'
        ? 'text-warn'
        : 'text-accent';

  return createPortal(
    <div
      data-global-toast
      style={{ zIndex: LAYERS.TOAST }}
      className="pointer-events-none fixed inset-x-0 top-14 flex justify-center px-4"
    >
      <div
        key={toastMessage.id}
        role="status"
        aria-live="polite"
        className="lumen-anim-popover pointer-events-auto flex max-w-md items-center gap-2.5 rounded-[16px] border border-line bg-elevated px-4 py-2 text-label font-medium text-fg shadow-lm-md"
      >
        <Icon className={`h-4 w-4 shrink-0 ${iconCls}`} />
        <span className="min-w-0 break-words">{toastMessage.text}</span>
        <button
          type="button"
          onClick={clearToast}
          aria-label={t.toast.dismiss}
          className="lm-dismiss ml-1 flex size-[28px] shrink-0 items-center justify-center rounded-full text-fg-faint hover:bg-hover hover:text-fg cursor-pointer"
        >
          <X className="h-3.5 w-3.5" />
        </button>
      </div>
    </div>,
    document.body,
  );
}
