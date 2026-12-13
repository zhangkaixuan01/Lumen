let studioPreloadPromise: Promise<unknown> | null = null;

/**
 * Warm the CanvasWorkspaceShell + InfiniteCanvas code-split bundle once so
 * clicking into any canvas transitions in 0ms without a lazy chunk waterfall.
 */
export function preloadCanvasStudioChunks(): Promise<unknown> {
  if (!studioPreloadPromise) {
    studioPreloadPromise = import('@/components/layout/CanvasWorkspaceShell').catch((err) => {
      studioPreloadPromise = null;
      throw err;
    });
  }
  return studioPreloadPromise;
}

/**
 * Schedule a non-blocking background preload during browser idle time
 * while the user is browsing Home or Workspace.
 */
export function scheduleIdleStudioPreload(): () => void {
  if (typeof window === 'undefined' || studioPreloadPromise) {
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
