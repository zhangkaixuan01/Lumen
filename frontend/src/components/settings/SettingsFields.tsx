import { Loader2 } from 'lucide-react';
import { type ReactNode } from 'react';
import { useCopy } from '@/lib/localeText';

export const PANEL_CLS = 'rounded-[16px] border border-line bg-panel p-5 shadow-lm-sm sm:p-6';

export function SettingsSectionLoading() {
  const copy = useCopy();
  return (
    <div role="status" className={`${PANEL_CLS} flex items-center justify-center py-16 text-fg-faint`}>
      <Loader2 aria-hidden="true" className="h-5 w-5 animate-spin" />
      <span className="sr-only">{copy('正在加载设置', '正在載入設定', 'Loading settings')}</span>
    </div>
  );
}

export function FieldBlock({
  label,
  htmlFor,
  required,
  meta,
  hint,
  className = '',
  children,
}: {
  label: ReactNode;
  htmlFor?: string;
  required?: boolean;
  meta?: ReactNode;
  hint?: ReactNode;
  className?: string;
  children: ReactNode;
}) {
  return (
    <div className={className}>
      <div className="mb-1.5 flex items-center justify-between gap-2">
        {htmlFor ? (
          <label htmlFor={htmlFor} className="text-[12px] font-medium text-fg-muted">
            {label}
            {required && <span className="ml-0.5 text-danger">*</span>}
          </label>
        ) : (
          <div className="text-[12px] font-medium text-fg-muted">
            {label}
            {required && <span className="ml-0.5 text-danger">*</span>}
          </div>
        )}
        {meta && <span className="text-[11px] text-fg-faint tabular-nums">{meta}</span>}
      </div>
      {children}
      {hint && <div className="mt-1.5 text-[12px] leading-relaxed text-fg-faint">{hint}</div>}
    </div>
  );
}
