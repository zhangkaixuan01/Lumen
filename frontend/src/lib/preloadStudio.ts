import { getOrCreateDevSingleton } from '@/store/devSingleton';

const preloadBag = getOrCreateDevSingleton<{
  studioPreloadLoader: (() => Promise<unknown>) | null;
  studioPreloadPromise: Promise<unknown> | null;
}>('preloadStudio:bag', () => ({
  studioPreloadLoader: null,
  studioPreloadPromise: null,
}));

/**
 * Registered once by `App.tsx` (which already owns the lazy `CanvasWorkspaceShell` import)
 * so stores and helpers can trigger chunk warming without adding a reverse Vite HMR edge
 * from UI components back into core Zustand stores.
 */
export function registerStudioPreloader(loader: () => Promise<unknown>): void {
  preloadBag.studioPreloadLoader = loader;
}

/**
 * Warm the CanvasWorkspaceShell + InfiniteCanvas code-split bundle once so
 * clicking into any canvas transitions in 0ms without a lazy chunk waterfall.
 */
export function preloadCanvasStudioChunks(): Promise<unknown> {
  if (!preloadBag.studioPreloadLoader) {
    return Promise.resolve(null);
  }
  if (!preloadBag.studioPreloadPromise) {
    preloadBag.studioPreloadPromise = preloadBag.studioPreloadLoader().catch((err) => {
      preloadBag.studioPreloadPromise = null;
      throw err;
    });
  }
  return preloadBag.studioPreloadPromise;
}

/**
 * Schedule a non-blocking background preload during browser idle time
 * while the user is browsing Home or Workspace.
 */
export function scheduleIdleStudioPreload(): () => void {
  if (typeof window === 'undefined' || preloadBag.studioPreloadPromise) {
    return () => {};
  }
  const connection = (
    navigator as Navigator & {
      connection?: { saveData?: boolean; effectiveType?: string };
    }
  ).connection;
  if (
    !navigator.onLine ||
    connection?.saveData ||
    ['slow-2g', '2g', '3g'].includes(connection?.effectiveType ?? '')
  ) {
    return () => {};
  }
  const win = window as Window & {
    requestIdleCallback?: (cb: () => void, opts?: { timeout: number }) => number;
    cancelIdleCallback?: (id: number) => void;
  };
  if (typeof win.requestIdleCallback === 'function') {
    const idleId = win.requestIdleCallback(
      () => {
        void preloadCanvasStudioChunks().catch(() => {});
      },
      { timeout: 1200 },
    );
    return () => {
      win.cancelIdleCallback?.(idleId);
    };
  }
  const timer = window.setTimeout(() => {
    void preloadCanvasStudioChunks().catch(() => {});
  }, 1500);
  return () => window.clearTimeout(timer);
}
