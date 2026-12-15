import { RefreshCw } from 'lucide-react';
import { Tooltip } from '@/components/ui';

export interface NodeErrorBannerProps {
  message?: string | null;
  canRetry?: boolean;
  onRetry?: () => void;
  className?: string;
  retryClassName?: string;
}

export function NodeErrorBanner({
  message,
  canRetry = false,
  onRetry,
  className = 'nodrag absolute inset-x-2 bottom-2 z-20 flex items-center justify-between gap-2 rounded-[8px] border border-danger/30 bg-elevated/95 px-2.5 py-1.5 text-[11px] text-danger shadow-lm-sm',
  retryClassName = 'inline-flex shrink-0 items-center gap-1 font-medium text-fg hover:text-accent cursor-pointer',
}: NodeErrorBannerProps) {
  const fullMessage = (message || '').trim() || '生成失败';

  return (
    <div
      onClick={(e) => e.stopPropagation()}
      onMouseDown={(e) => e.stopPropagation()}
      className={className}
    >
      <Tooltip
        label={
          <span className="block whitespace-pre-wrap break-words [overflow-wrap:anywhere] text-left leading-relaxed">
            {fullMessage}
          </span>
        }
        side="top"
        toggleOnClick
        maxWidthClass="max-w-[min(420px,calc(100vw-24px))]"
        wrapperClassName="min-w-0 flex-1"
      >
        <span className="block w-full truncate cursor-help">{fullMessage}</span>
      </Tooltip>
      {canRetry && onRetry && (
        <button
          type="button"
          onClick={(e) => {
            e.stopPropagation();
            onRetry();
          }}
          className={retryClassName}
        >
          <RefreshCw className="h-3 w-3" strokeWidth={1.75} />
          <span>重试</span>
        </button>
      )}
    </div>
  );
}
