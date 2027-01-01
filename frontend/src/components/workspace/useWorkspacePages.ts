import { useCallback, useEffect, useRef, useState } from 'react';
import { fetchWorkspacePage, type CanvasCursor, type CanvasSort } from '@/api/workspace';
import type { CanvasSummary, SpaceType } from '@/types/canvas';

interface Query {
  spaceType: SpaceType;
  teamId: string | null;
  folderId?: string;
  userId?: string;
  search: string;
  sort: CanvasSort;
  enabled: boolean;
}

export const BATCH_LIMIT = 200;

export function useWorkspacePages(query: Query) {
  const { spaceType, teamId, folderId, userId, search, sort, enabled } = query;
  const [debounced, setTerm] = useState(search);
  const term = search ? debounced : '';
  useEffect(() => {
    if (!search) {
      setTerm('');
      return;
    }
    const timer = window.setTimeout(() => setTerm(search), 250);
    return () => window.clearTimeout(timer);
  }, [search]);

  const [canvases, setCanvases] = useState<CanvasSummary[]>([]);
  const [total, setTotal] = useState<number>();
  const [more, setMore] = useState(false);
  const [busy, setBusy] = useState<'first' | 'next' | 'all' | 'refresh' | null>('first');
  const [failed, setFailed] = useState(false);
  const request = useRef<AbortController | null>(null);
  const cursor = useRef<CanvasCursor | undefined>(undefined);
  const scope = JSON.stringify([userId, spaceType, teamId, folderId, term, sort, enabled]);
  const active = useRef('');
  const visibleCount = useRef(0);
  visibleCount.current = canvases.length;
  const fetchPages = useCallback(
    async (mode: 'first' | 'next' | 'all' | 'refresh', owned?: (c: CanvasSummary) => boolean) => {
      if (active.current !== scope) return;
      if (mode === 'first') {
        request.current?.abort();
        cursor.current = undefined;
        setCanvases([]);
        setTotal(undefined);
        setMore(false);
        setFailed(false);
        if (!enabled) {
          setBusy(null);
          return;
        }
      } else if (mode === 'refresh') {
        if (!enabled || request.current) return;
      } else if (request.current || !cursor.current) return;
      const controller = new AbortController();
      request.current = controller;
      const { signal } = controller;
      setBusy(mode);
      setFailed(false);
      // Publish only complete pages. A failed "select all" never partially selects a batch.
      const added = new Map<string, CanvasSummary>();
      let firstTotal: number | undefined;
      let ownedCount = 0;
      let next = mode === 'refresh' ? undefined : cursor.current;
      try {
        do {
          const page = await fetchWorkspacePage(
            {
              spaceType,
              teamId,
              folderId,
              rootOnly: !folderId,
              search: term,
              sort,
              signal,
            },
            next,
          );
          if (signal.aborted) return;
          for (const row of page.items) {
            if (owned?.(row) && !added.has(row.id)) ownedCount++;
            added.set(row.id, row);
          }
          next = page.next;
          firstTotal ??= page.total;
          if (ownedCount > BATCH_LIMIT) break;
        } while (next && (mode === 'all' || (mode === 'refresh' && added.size < visibleCount.current)));
        if (mode === 'first' || mode === 'refresh') setTotal(firstTotal);
        cursor.current = next;
        setMore(!!next);
        setCanvases((prev) => {
          if (mode === 'refresh') return [...added.values()];
          const byId = new Map(prev.map((c) => [c.id, c]));
          for (const [id, row] of added) byId.set(id, row);
          return [...byId.values()];
        });
        return [...added.values()];
      } catch {
        if (!signal.aborted) setFailed(true);
      } finally {
        if (request.current === controller) {
          request.current = null;
          setBusy(null);
        }
      }
    },
    [scope, spaceType, teamId, folderId, term, sort, enabled],
  );

  const refresh = useCallback(() => fetchPages('refresh'), [fetchPages]);
  // A successful mutation or a permission event invalidates earlier reads.
  // Keep the current depth and selection until a new complete page set arrives.
  const revalidate = useCallback(() => {
    if (active.current !== scope || !enabled) return;
    request.current?.abort();
    request.current = null;
    return fetchPages('refresh');
  }, [enabled, fetchPages, scope]);
  const reload = useCallback(() => fetchPages('first'), [fetchPages]);
  useEffect(() => {
    active.current = scope;
    void reload();
    return () => {
      active.current = '';
      request.current?.abort();
      request.current = null;
    };
  }, [reload, scope]);

  const cancelBatch = useCallback(() => {
    if (busy !== 'all') return;
    request.current?.abort();
  }, [busy]);

  const loading = term !== search || busy === 'first' || scope !== active.current;
  return {
    canvases,
    setCanvases,
    more,
    total,
    busy,
    loading,
    failed,
    reload,
    refresh,
    revalidate,
    fetchPages,
    cancelBatch,
  };
}
