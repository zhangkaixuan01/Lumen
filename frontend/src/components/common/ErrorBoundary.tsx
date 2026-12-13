import { Component, type ErrorInfo, type ReactNode } from 'react';
import { createPortal } from 'react-dom';
import { AlertTriangle, RefreshCw, RotateCcw, X } from 'lucide-react';
import { useEscapeLayer } from '@/hooks/useEscapeLayer';
import { LAYERS } from '@/lib/layers';

export interface ErrorBoundaryProps {
  children: ReactNode;
  resetKeys?: readonly unknown[];
  onReset?: () => void;
  variant?: 'page' | 'panel' | 'modal';
}

interface ErrorBoundaryState {
  hasError: boolean;
  error: Error | null;
  isChunkError: boolean;
  recentChunkReload: boolean;
}

const CHUNK_RELOAD_TS_KEY = 'lumen_chunk_reload_ts';
const CHUNK_RELOAD_WINDOW_MS = 30_000;
const MODAL_ERROR_Z_INDEX =
  Math.max(LAYERS.PERMISSION_MODAL, LAYERS.CONFIRM_DIALOG, LAYERS.SETTINGS) + 10;
const CHUNK_ERROR_PATTERN =
  /Failed to fetch dynamically imported module|Importing a module script failed|ChunkLoadError|error loading dynamically imported module|Unable to preload CSS/i;

function isChunkLoadError(err: unknown): boolean {
  if (!err) return false;
  const name = err instanceof Error ? err.name : '';
  const msg = err instanceof Error ? err.message : String(err);
  return name === 'ChunkLoadError' || CHUNK_ERROR_PATTERN.test(msg);
}

function areResetKeysEqual(
  prev?: readonly unknown[],
  next?: readonly unknown[],
): boolean {
  if (prev === next) return true;
  if (!prev || !next || prev.length !== next.length) return false;
  for (let i = 0; i < prev.length; i += 1) {
    if (!Object.is(prev[i], next[i])) return false;
  }
  return true;
}

function recordChunkReloadTimestamp(): void {
  if (typeof window === 'undefined') return;
  try {
    window.sessionStorage.setItem(CHUNK_RELOAD_TS_KEY, String(Date.now()));
  } catch {
    // Ignore storage access errors (private mode / blocked storage)
  }
}

function hasRecentChunkReload(): boolean {
  if (typeof window === 'undefined') return false;
  try {
    const raw = window.sessionStorage.getItem(CHUNK_RELOAD_TS_KEY);
    if (!raw) return false;
    const ts = Number(raw);
    if (!Number.isFinite(ts) || ts <= 0) return false;
    const elapsed = Date.now() - ts;
    return elapsed >= 0 && elapsed < CHUNK_RELOAD_WINDOW_MS;
  } catch {
    return false;
  }
}

function ModalEscapeDismiss({
  active,
  onDismiss,
}: {
  active: boolean;
  onDismiss: () => void;
}) {
  useEscapeLayer(
    active,
    () => {
      onDismiss();
      return true;
    },
    MODAL_ERROR_Z_INDEX,
  );
  return null;
}

export class ErrorBoundary extends Component<ErrorBoundaryProps, ErrorBoundaryState> {
  state: ErrorBoundaryState = {
    hasError: false,
    error: null,
    isChunkError: false,
    recentChunkReload: false,
  };

  static getDerivedStateFromError(error: Error): ErrorBoundaryState {
    const isChunkError = isChunkLoadError(error);
    return {
      hasError: true,
      error,
      isChunkError,
      recentChunkReload: isChunkError ? hasRecentChunkReload() : false,
    };
  }

  componentDidCatch(error: Error, errorInfo: ErrorInfo): void {
    console.error('[ErrorBoundary]', error, errorInfo);
  }

  componentDidUpdate(prevProps: ErrorBoundaryProps): void {
    if (
      this.state.hasError &&
      !areResetKeysEqual(prevProps.resetKeys, this.props.resetKeys)
    ) {
      this.setState({
        hasError: false,
        error: null,
        isChunkError: false,
        recentChunkReload: false,
      });
    }
  }

  private handleReset = (): void => {
    try {
      this.props.onReset?.();
    } catch (err) {
      console.error('[ErrorBoundary] onReset failed', err);
    }
    this.setState({
      hasError: false,
      error: null,
      isChunkError: false,
      recentChunkReload: false,
    });
  };

  private handleReload = (): void => {
    if (this.state.isChunkError) {
      recordChunkReloadTimestamp();
    }
    if (typeof window !== 'undefined') {
      window.location.reload();
    }
  };

  render(): ReactNode {
    // Happy path: return children directly with ZERO extra wrapper DOM elements
    if (!this.state.hasError) {
      return this.props.children;
    }

    const { variant = 'page', onReset } = this.props;
    const { error, isChunkError, recentChunkReload } = this.state;
    const isChunkReloadLoop = isChunkError && recentChunkReload;
    const canDismissModal = variant === 'modal' && Boolean(onReset);

    const title = isChunkReloadLoop
      ? '资源加载仍未恢复'
      : isChunkError
        ? '检测到新版本资源更新'
        : '页面渲染遇到异常';
    const description = isChunkReloadLoop
      ? '刷新后仍无法加载最新资源，请检查网络连接或使用 Ctrl+Shift+R 强制刷新缓存。'
      : isChunkError
        ? canDismissModal
          ? '应用资源已发布更新，当前弹窗模块缓存已失效。你可以先关闭弹窗保留画布状态，或刷新页面加载最新版本。'
          : '应用资源已发布更新，当前页面缓存的模块已失效。请刷新页面加载最新版本。'
        : variant === 'modal'
          ? '当前弹窗视图发生渲染错误，画布数据不受影响。你可以关闭弹窗或刷新页面。'
          : variant === 'panel'
            ? '该工作区面板发生渲染错误，你可以尝试重新加载此面板或刷新整个页面。'
            : '应用遇到了意外的渲染错误，你可以点击重试恢复，或刷新页面重新进入。';

    const detailMessage =
      (!isChunkError || isChunkReloadLoop) && error?.message ? error.message.trim() : '';

    const card = (
      <div
        role={variant === 'modal' ? 'alertdialog' : 'alert'}
        aria-modal={variant === 'modal' ? true : undefined}
        className="w-full max-w-[400px] rounded-[14px] border border-line-strong bg-elevated p-5 text-fg shadow-lm-lg"
      >
        <div className="flex items-start gap-3">
          <div
            className={`mt-0.5 flex h-9 w-9 shrink-0 items-center justify-center rounded-[10px] border ${
              isChunkReloadLoop
                ? 'border-warn/30 bg-warn/12 text-warn'
                : isChunkError
                  ? 'border-accent/25 bg-accent-soft text-accent'
                  : 'border-danger/25 bg-danger/12 text-danger'
            }`}
          >
            {isChunkError && !isChunkReloadLoop ? (
              <RefreshCw className="h-4 w-4" strokeWidth={1.75} />
            ) : (
              <AlertTriangle className="h-4 w-4" strokeWidth={1.75} />
            )}
          </div>
          <div className="min-w-0 flex-1">
            <h2 className="text-[14px] font-semibold leading-snug text-fg">{title}</h2>
            <p className="mt-1 text-[12px] leading-relaxed text-fg-muted">{description}</p>
          </div>
        </div>

        {detailMessage && (
          <div className="mt-3 max-h-24 overflow-y-auto rounded-[8px] border border-line bg-control px-2.5 py-2 font-mono text-[11px] leading-relaxed break-all text-fg-faint">
            {detailMessage}
          </div>
        )}

        <div className="mt-4 flex items-center justify-end gap-2">
          {canDismissModal ? (
            <button
              type="button"
              onClick={this.handleReset}
              className="lm-press inline-flex h-8 items-center justify-center gap-1.5 rounded-full border border-line-strong bg-panel px-3.5 text-[12px] font-medium text-fg shadow-lm-sm transition-colors hover:bg-hover cursor-pointer"
            >
              <X className="h-3.5 w-3.5" strokeWidth={1.75} />
              <span>关闭弹窗</span>
            </button>
          ) : (
            !isChunkError && (
              <button
                type="button"
                onClick={this.handleReset}
                className="lm-press inline-flex h-8 items-center justify-center gap-1.5 rounded-full border border-line-strong bg-panel px-3.5 text-[12px] font-medium text-fg shadow-lm-sm transition-colors hover:bg-hover cursor-pointer"
              >
                <RotateCcw className="h-3.5 w-3.5" strokeWidth={1.75} />
                <span>重试</span>
              </button>
            )
          )}
          <button
            type="button"
            onClick={this.handleReload}
            className="lm-press inline-flex h-8 items-center justify-center gap-1.5 rounded-full bg-cta px-4 text-[12px] font-medium text-cta-fg shadow-lm-cta transition-colors hover:bg-cta-hover cursor-pointer"
          >
            <RefreshCw className="h-3.5 w-3.5" strokeWidth={1.75} />
            <span>刷新页面</span>
          </button>
        </div>
      </div>
    );

    if (variant === 'modal') {
      const modalContent = (
        <div
          style={{ zIndex: MODAL_ERROR_Z_INDEX }}
          onClick={
            canDismissModal
              ? (e) => {
                  if (e.target === e.currentTarget) {
                    this.handleReset();
                  }
                }
              : undefined
          }
          className="fixed inset-0 flex items-center justify-center bg-scrim p-4 backdrop-blur-sm"
        >
          {canDismissModal && (
            <ModalEscapeDismiss active onDismiss={this.handleReset} />
          )}
          {card}
        </div>
      );
      return typeof document !== 'undefined'
        ? createPortal(modalContent, document.body)
        : modalContent;
    }

    if (variant === 'panel') {
      return (
        <div className="flex h-full w-full flex-1 items-center justify-center bg-shell p-6 text-fg">
          {card}
        </div>
      );
    }

    return (
      <div className="flex min-h-screen w-full items-center justify-center bg-shell p-6 text-fg">
        {card}
      </div>
    );
  }
}
