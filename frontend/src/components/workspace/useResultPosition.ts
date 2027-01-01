import { useLayoutEffect, useRef } from 'react';
import { rememberResult, type WorkspaceResult } from '@/lib/workspaceHistory';
import type { useWorkspacePages } from './useWorkspacePages';

type Result = Omit<WorkspaceResult, 'top' | 'anchor' | 'offset'>;

export function useResultPosition(
  initial: WorkspaceResult | undefined,
  result: Result,
  pages: ReturnType<typeof useWorkspacePages>,
  foldersLoading: boolean,
) {
  const main = useRef<HTMLElement>(null);
  const restoring = useRef(initial);
  const saved = useRef<WorkspaceResult | null>(null);
  const identity = JSON.stringify([result.user, result.team, result.folder, result.search, result.kind, result.sort, result.view]);
  const previous = useRef(identity);

  useLayoutEffect(() => {
    const element = main.current;
    if (!element || !result.user) return;
    if (identity !== previous.current) {
      restoring.current = undefined;
      previous.current = identity;
      element.scrollTop = 0;
    }
    const target = restoring.current;
    if (target) {
      if (pages.loading || foldersLoading || pages.busy || pages.failed) return;
      if (pages.more && result.kind !== 'folders') {
        const missingOpened = target.openedCanvasId && !pages.canvases.some(row => row.id === target.openedCanvasId);
        if (pages.canvases.length < target.loaded || missingOpened) {
          // A new arrival can push the last card over a page boundary. Look
          // ahead once, without scanning an entire workspace for a deleted card.
          if (pages.canvases.length >= target.loaded) restoring.current = { ...target, openedCanvasId: undefined };
          void pages.fetchPages('next');
          return;
        }
      }
      const anchor = target.anchor && Array.from(element.querySelectorAll<HTMLElement>('[data-result]'))
        .find(row => row.dataset.result === target.anchor);
      element.scrollTop = anchor
        ? element.scrollTop + anchor.getBoundingClientRect().top - element.getBoundingClientRect().top - (target.offset ?? 0)
        : target.top;
      restoring.current = undefined;
    }
    saved.current = { ...result, top: element.scrollTop };
    rememberResult(saved.current);
  });

  useLayoutEffect(() => {
    const element = main.current;
    if (!element) return;
    const cancel = () => { restoring.current = undefined; };
    element.addEventListener('wheel', cancel);
    element.addEventListener('touchstart', cancel);
    return () => {
      element.removeEventListener('wheel', cancel);
      element.removeEventListener('touchstart', cancel);
      // Capture once, before the DOM is detached. No layout reads per scroll.
      const current = saved.current;
      if (!current || restoring.current) return;
      current.top = element.scrollTop;
      if (!current.top) return;
      const top = element.getBoundingClientRect().top;
      const row = Array.from(element.querySelectorAll<HTMLElement>('[data-result]'))
        .find(item => item.getBoundingClientRect().bottom > top);
      if (row) {
        current.anchor = row.dataset.result;
        current.offset = row.getBoundingClientRect().top - top;
      }
    };
  }, []);
  return main;
}
