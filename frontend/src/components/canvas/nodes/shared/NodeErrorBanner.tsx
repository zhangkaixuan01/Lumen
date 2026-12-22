import { useState } from 'react';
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
  className = 'nodrag absolute inset-x-2 bottom-2 z-20 flex items-start justify-between gap-2 rounded-[8px] border border-danger/35 bg-elevated/96 px-2.5 py-1.5 text-[11px] text-danger shadow-lm-md backdrop-blur-sm',
  retryClassName = 'inline-flex shrink-0 items-center gap-1 pt-0.5 font-medium text-fg hover:text-accent cursor-pointer',
}: NodeErrorBannerProps) {
  const fullMessage = (message || '').trim() || '生成失败';
  const [expanded, setExpanded] = useState(false);

  return (
    <div
      onClick={(e) => e.stopPropagation()}
      onMouseDown={(e) => e.stopPropagation()}
      onPointerDown={(e) => e.stopPropagation()}
      className={className}
    >
      <Tooltip
        label={
          <span className="block max-h-60 overflow-y-auto whitespace-pre-wrap break-words [overflow-wrap:anywhere] text-left leading-relaxed">
            {fullMessage}
          </span>
        }
        side="top"
        maxWidthClass="max-w-[min(440px,calc(100vw-24px))]"
        wrapperClassName="min-w-0 flex-1"
      >
        <button
          type="button"
          onClick={(e) => {
            e.stopPropagation();
            setExpanded((prev) => !prev);
          }}
          title="悬停或点击查看完整错误详情"
          className={`block w-full text-left leading-snug break-words [overflow-wrap:anywhere] cursor-pointer ${
            expanded
              ? 'nowheel max-h-28 overflow-y-auto whitespace-pre-wrap pr-1'
              : 'line-clamp-2'
          }`}
        >
          {fullMessage}
        </button>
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
