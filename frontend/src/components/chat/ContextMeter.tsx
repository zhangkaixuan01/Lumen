import { memo, useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import {
  Archive,
  ChevronDown,
  ChevronRight,
  Loader2,
  Minimize2,
  Zap,
} from 'lucide-react';
import { formatTokens } from '@/components/chat/chatHelpers';
import { useEscapeLayer } from '@/hooks/useEscapeLayer';
import { LAYERS } from '@/lib/layers';
import { useCanvasStore } from '@/store/useCanvasStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import {
  DEFAULT_CONTEXT_WINDOW,
  DEFAULT_LIMIT_TOKENS,
  type ThreadContextUsage,
} from '@/types/canvas';

const RADIUS = 6;
const CIRCUMFERENCE = 2 * Math.PI * RADIUS;

function formatContextWindowLabel(n: number): string {
  if (!Number.isFinite(n) || n <= 0) return '1M';
  if (n >= 1_000_000) {
    const m = n / 1_000_000;
    return Number.isInteger(m) || Math.abs(m - Math.round(m)) < 0.08
      ? `${Math.round(m)}M`
      : `${m.toFixed(1)}M`;
  }
  return formatTokens(n);
}

export function cleanCompactedSummaryText(raw: string): string {
  return raw
    .replace(/^\s*<compacted-summary>\s*/i, '')
    .replace(/\s*<\/compacted-summary>\s*$/i, '')
    .trim();
}

export interface ContextMeterProps {
  usage?: ThreadContextUsage;
  isRunBusy: boolean;
  compacting: boolean;
  compact?: boolean;
  onCompact: () => void;
}

export const ContextMeter = memo(function ContextMeter({
  usage,
  isRunBusy,
  compacting,
  compact = false,
  onCompact,
}: ContextMeterProps) {
  const activeCanvasId = useCanvasStore((s) => s.activeCanvasId);
  const activeThreadId = useCanvasStore((s) => s.activeThreadId);
  const receptionOpen = useCanvasStore((s) => s.receptionOpen);
  const settingsModalOpen = useRuntimeStore((s) => s.settingsModalOpen);
  const receptionWidth = useRuntimeStore((s) => s.receptionWidth);

  const [open, setOpen] = useState(false);
  const [summaryOpen, setSummaryOpen] = useState(false);
  const [popoverPos, setPopoverPos] = useState<{ top: number; left: number }>({
    top: 52,
    left: 16,
  });

  const triggerRef = useRef<HTMLButtonElement | null>(null);
  const popoverRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    if (!receptionOpen || settingsModalOpen) {
      setOpen(false);
    }
  }, [receptionOpen, settingsModalOpen]);

  useEffect(() => {
    setOpen(false);
  }, [activeCanvasId, activeThreadId]);

  useEscapeLayer(open && receptionOpen, () => setOpen(false), LAYERS.SETTINGS);

  const tokens = Math.max(0, usage?.tokens ?? 0);
  const limitTokens = Math.max(1, usage?.limit_tokens ?? DEFAULT_LIMIT_TOKENS);
  const contextWindow = usage?.context_window ?? DEFAULT_CONTEXT_WINDOW;
  const compactedCount = Math.max(0, usage?.compacted_count ?? 0);
  const cacheHitPct =
    typeof usage?.cache_hit_rate === 'number' && Number.isFinite(usage.cache_hit_rate)
      ? Math.round(
          usage.cache_hit_rate <= 1 ? usage.cache_hit_rate * 100 : usage.cache_hit_rate,
        )
      : null;

  const percent = Math.min(100, Math.max(0, Math.round((tokens / limitTokens) * 100)));
  const isDanger = percent > 92;
  const isWarn = !isDanger && percent > 75;

  const hasExplicitBreakdown =
    typeof usage?.system_tokens === 'number' ||
    typeof usage?.tools_tokens === 'number' ||
    typeof usage?.message_tokens === 'number';
  const systemTokens = Math.max(0, usage?.system_tokens ?? 0);
  const toolsTokens = Math.max(0, usage?.tools_tokens ?? 0);
  const messageTokens = Math.max(
    0,
    usage?.message_tokens ?? 0,
    tokens - systemTokens - toolsTokens,
  );
  const breakdownTotal = systemTokens + toolsTokens + messageTokens;

  const segments =
    percent <= 0
      ? []
      : breakdownTotal > 0
        ? [
            {
              key: 'system',
              width: (percent * systemTokens) / breakdownTotal,
              colorClass: 'bg-mod-text',
            },
            {
              key: 'tools',
              width: (percent * toolsTokens) / breakdownTotal,
              colorClass: 'bg-mod-video',
            },
            {
              key: 'messages',
              width: (percent * messageTokens) / breakdownTotal,
              colorClass: isDanger ? 'bg-danger' : isWarn ? 'bg-warn' : 'bg-ok',
            },
          ].filter((seg) => seg.width > 0)
        : [
            {
              key: 'total',
              width: percent,
              colorClass: isDanger ? 'bg-danger' : isWarn ? 'bg-warn' : 'bg-ok',
            },
          ];

  const summaryPreview =
    compactedCount > 0 && usage?.summary_preview
      ? cleanCompactedSummaryText(usage.summary_preview)
      : '';

  const updateAnchorPosition = useCallback(() => {
    const btn = triggerRef.current;
    if (!btn) return;
    const rect = btn.getBoundingClientRect();
    const popWidth = Math.min(300, window.innerWidth - 24);
    const maxLeft = Math.max(12, window.innerWidth - popWidth - 12);
    const left = Math.min(Math.max(12, rect.right - popWidth), maxLeft);
    const top = Math.max(12, Math.min(window.innerHeight - 60, rect.bottom + 6));
    setPopoverPos({ top, left });
  }, []);

  useLayoutEffect(() => {
    if (!open) return;
    updateAnchorPosition();
  }, [open, receptionWidth, updateAnchorPosition]);

  useEffect(() => {
    if (!open) return;
    const onPointerDown = (e: PointerEvent) => {
      const tgt = e.target as Node | null;
      if (!tgt) return;
      if (triggerRef.current?.contains(tgt)) return;
      if (popoverRef.current?.contains(tgt)) return;
      setOpen(false);
    };
    const onResizeOrScroll = () => updateAnchorPosition();

    window.addEventListener('pointerdown', onPointerDown, true);
    window.addEventListener('resize', onResizeOrScroll);
    return () => {
      window.removeEventListener('pointerdown', onPointerDown, true);
      window.removeEventListener('resize', onResizeOrScroll);
    };
  }, [open, updateAnchorPosition]);

  const strokeColorClass = isDanger
    ? 'stroke-danger'
    : isWarn
      ? 'stroke-warn'
      : 'stroke-fg-muted';

  const triggerToneClass = isDanger
    ? 'bg-danger/12 text-danger hover:bg-danger/18'
    : isWarn
      ? 'bg-warn/12 text-warn hover:bg-warn/18'
      : open
        ? 'bg-control text-fg'
        : 'text-fg-muted hover:bg-control hover:text-fg';

  const canCompact = tokens >= 2000 && !isRunBusy && !compacting;
  const compactDisabledHint = isRunBusy
    ? '当前会话运行中，请等待完成后再整理记忆'
    : tokens < 2000
      ? '当前上下文体量较小（< 2K），无需压缩'
      : undefined;

  return (
    <>
      <button
        ref={triggerRef}
        type="button"
        aria-haspopup="dialog"
        aria-expanded={open}
        title={`上下文预算已用 ${percent}%（~${formatTokens(tokens)} / ${formatTokens(limitTokens)}）`}
        onClick={() => setOpen((v) => !v)}
        className={`inline-flex h-7 shrink-0 items-center gap-1 rounded-[8px] font-mono text-[11px] font-medium tabular-nums transition-colors cursor-pointer ${
          compact ? 'w-7 justify-center px-0' : 'px-2'
        } ${triggerToneClass}`}
      >
        <svg viewBox="0 0 16 16" width="16" height="16" aria-hidden="true" className="shrink-0">
          <circle
            cx="8"
            cy="8"
            r={RADIUS}
            fill="none"
            strokeWidth="2"
            className="stroke-line-strong"
          />
          {percent > 0 && (
            <circle
              cx="8"
              cy="8"
              r={RADIUS}
              fill="none"
              strokeWidth="2"
              strokeLinecap="round"
              strokeDasharray={`${(CIRCUMFERENCE * percent) / 100} ${CIRCUMFERENCE}`}
              transform="rotate(-90 8 8)"
              className={`transition-[stroke-dasharray] duration-300 ${strokeColorClass}`}
            />
          )}
        </svg>
        {!compact && <span>{percent}%</span>}
        {!compact && cacheHitPct !== null && cacheHitPct > 0 && (
          <span
            title={`KV 缓存命中率 ${cacheHitPct}%`}
            className="inline-flex items-center gap-0.5 rounded-[5px] bg-ok/12 px-1 py-0.5 text-[11px] font-medium text-ok"
          >
            <Zap className="h-2.5 w-2.5" strokeWidth={1.75} />
            <span>{cacheHitPct}%</span>
          </span>
        )}
      </button>

      {open &&
        typeof document !== 'undefined' &&
        createPortal(
          <div
            ref={popoverRef}
            role="dialog"
            aria-label="会话上下文预算详情"
            onKeyDown={(e) => {
              if (e.key === 'Escape') {
                setOpen(false);
                return;
              }
              e.stopPropagation();
            }}
            style={{ top: popoverPos.top, left: popoverPos.left, zIndex: LAYERS.SETTINGS }}
            className="lumen-anim-popover-tr fixed max-h-[calc(100dvh-64px)] w-[300px] max-w-[calc(100vw-24px)] overflow-y-auto rounded-[12px] border border-line-strong bg-elevated p-[18px] text-[12px] text-fg shadow-lm-lg"
          >
            {/* Header */}
            <div className="flex items-baseline justify-between gap-2">
              <span className="font-semibold text-fg">
                上下文预算已用{' '}
                <span className={isDanger ? 'text-danger' : isWarn ? 'text-warn' : 'text-fg'}>
                  {percent}%
                </span>
              </span>
              <span className="font-mono text-[11px] font-medium text-fg-muted tabular-nums">
                ~{formatTokens(tokens)} / {formatTokens(limitTokens)}
              </span>
            </div>
            <p className="mt-0.5 text-[11px] text-fg-faint tabular-nums">
              DeepSeek 物理窗口 {formatContextWindowLabel(contextWindow)} · 自动无损归档保护中
            </p>

            {/* 3-Color Proportional Progress Bar */}
            <div className="mt-3 mb-2.5 flex h-1.5 w-full gap-0.5 overflow-hidden rounded-full bg-control">
              {segments.map((seg) => (
                <div
                  key={seg.key}
                  style={{ width: `${seg.width}%` }}
                  className={`h-full min-w-[2px] rounded-[1px] transition-all duration-300 ${seg.colorClass}`}
                />
              ))}
            </div>

            {/* Breakdown Legend Rows */}
            <dl className="space-y-1.5 text-[12px]">
              <div className="flex items-center justify-between gap-2">
                <dt className="flex items-center gap-2 text-fg-muted">
                  <span className="h-2 w-2 shrink-0 rounded-[2px] bg-mod-text" />
                  <span>系统指令</span>
                </dt>
                <dd className="font-mono text-fg tabular-nums">
                  {hasExplicitBreakdown ? `~${formatTokens(systemTokens)}` : '—'}
                </dd>
              </div>
              <div className="flex items-center justify-between gap-2">
                <dt className="flex items-center gap-2 text-fg-muted">
                  <span className="h-2 w-2 shrink-0 rounded-[2px] bg-mod-video" />
                  <span>工具定义</span>
                </dt>
                <dd className="font-mono text-fg tabular-nums">
                  {hasExplicitBreakdown ? `~${formatTokens(toolsTokens)}` : '—'}
                </dd>
              </div>
              <div className="flex items-center justify-between gap-2">
                <dt className="flex items-center gap-2 text-fg-muted">
                  <span
                    className={`h-2 w-2 shrink-0 rounded-[2px] ${
                      isDanger ? 'bg-danger' : isWarn ? 'bg-warn' : 'bg-ok'
                    }`}
                  />
                  <span>会话与画布黑板</span>
                </dt>
                <dd className="font-mono text-fg tabular-nums">~{formatTokens(messageTokens)}</dd>
              </div>
            </dl>

            {/* Metrics Row */}
            <div className="mt-3 flex items-center justify-between border-t border-line pt-2.5 text-[11px] text-fg-muted tabular-nums">
              <span>
                KV 缓存命中率{' '}
                <strong className="font-mono font-semibold text-fg">
                  {cacheHitPct !== null ? `${cacheHitPct}%` : '—'}
                </strong>
              </span>
              <span>
                本会话已归档{' '}
                <strong className="font-mono font-semibold text-fg">{compactedCount}</strong> 次
              </span>
            </div>

            {/* Collapsible Summary Preview */}
            {summaryPreview && (
              <div className="mt-2.5 border-t border-line pt-2">
                <button
                  type="button"
                  onClick={() => setSummaryOpen((v) => !v)}
                  className="flex w-full items-center justify-between rounded-[6px] py-0.5 text-left text-[11px] font-medium text-fg-muted hover:text-fg cursor-pointer"
                >
                  <span className="inline-flex items-center gap-1.5">
                    <Archive className="h-3 w-3 text-accent" strokeWidth={1.75} />
                    <span>最近归档摘要预览</span>
                  </span>
                  {summaryOpen ? (
                    <ChevronDown className="h-3.5 w-3.5 opacity-70" strokeWidth={1.75} />
                  ) : (
                    <ChevronRight className="h-3.5 w-3.5 opacity-70" strokeWidth={1.75} />
                  )}
                </button>
                {summaryOpen && (
                  <div className="mt-1.5 max-h-36 overflow-y-auto rounded-[8px] border border-line bg-panel p-2.5 text-[11px] leading-relaxed whitespace-pre-wrap text-fg-muted">
                    {summaryPreview}
                  </div>
                )}
              </div>
            )}

            {/* Action Button */}
            <button
              type="button"
              disabled={!canCompact}
              title={compactDisabledHint}
              onClick={() => {
                onCompact();
              }}
              className="mt-3 flex h-8 w-full items-center justify-center gap-1.5 rounded-[8px] border border-line bg-control px-3 text-[12px] font-medium text-fg transition-colors hover:border-line-strong hover:bg-hover disabled:opacity-45 cursor-pointer disabled:cursor-not-allowed"
            >
              {compacting ? (
                <Loader2 className="h-3.5 w-3.5 animate-spin" />
              ) : (
                <Minimize2 className="h-3.5 w-3.5" strokeWidth={1.75} />
              )}
              <span>{compacting ? '正在压缩整理...' : '立即压缩整理记忆'}</span>
            </button>
          </div>,
          document.body,
        )}
    </>
  );
});
