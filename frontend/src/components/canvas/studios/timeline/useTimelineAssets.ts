/**
 * Lazy, cached loaders for media anchors (waveform + markers) and the builtin SFX catalog.
 */
import { useEffect, useState } from 'react';
import {
  fetchMediaAnchorsApi,
  fetchSfxCatalogApi,
  type MediaAnchors,
  type SfxCatalogResponse,
} from '@/api/timeline';

const anchorsCache = new Map<string, MediaAnchors>();
const anchorsInflight = new Map<string, Promise<MediaAnchors | null>>();
const MAX_CACHE = 96;
const CONCURRENCY = 2;
let active = 0;
const queue: (() => void)[] = [];

function runQueued<T>(job: () => Promise<T>): Promise<T> {
  return new Promise<T>((resolve, reject) => {
    const start = () => {
      active += 1;
      job()
        .then(resolve, reject)
        .finally(() => {
          active -= 1;
          const next = queue.shift();
          if (next) next();
        });
    };
    if (active < CONCURRENCY) start();
    else queue.push(start);
  });
}

function cacheKey(canvasId: string, nodeId: string, url: string): string {
  return JSON.stringify([canvasId, nodeId, url]);
}

export function loadMediaAnchors(
  canvasId: string,
  nodeId: string,
  url: string,
): Promise<MediaAnchors | null> {
  const key = cacheKey(canvasId, nodeId, url);
  const cached = anchorsCache.get(key);
  if (cached) return Promise.resolve(cached);
  const inflight = anchorsInflight.get(key);
  if (inflight) return inflight;
  const p = runQueued(() => fetchMediaAnchorsApi(canvasId, nodeId))
    .then((a) => {
      if (a) {
        anchorsCache.set(key, a);
        while (anchorsCache.size > MAX_CACHE) {
          const oldest = anchorsCache.keys().next().value;
          if (oldest === undefined) break;
          anchorsCache.delete(oldest);
        }
        return a;
      }
      return null;
    })
    .catch(() => null)
    .finally(() => {
      anchorsInflight.delete(key);
    });
  anchorsInflight.set(key, p);
  return p;
}

/**
 * Loads anchors for the given `{nodeId,url}` refs (deduped). Returns a map nodeId → anchors.
 * Keyed by url so a regenerated node version refetches.
 */
export function useMediaAnchorsMap(
  canvasId: string | null,
  refs: { nodeId: string; url: string }[],
  enabled: boolean,
): Record<string, MediaAnchors | undefined> {
  const [map, setMap] = useState<Record<string, MediaAnchors | undefined>>({});
  const sig = JSON.stringify(
    [...refs]
      .filter((r) => Boolean(r.nodeId && r.url))
      .sort((a, b) => a.nodeId.localeCompare(b.nodeId) || a.url.localeCompare(b.url))
      .map((r) => [r.nodeId, r.url] as const),
  );

  useEffect(() => {
    if (!enabled || !canvasId) return;
    let cancelled = false;
    let pairs: [string, string][] = [];
    try {
      pairs = JSON.parse(sig) as [string, string][];
    } catch {
      pairs = [];
    }
    const list = pairs.map(([nodeId, url]) => ({ nodeId, url }));
    const initial: Record<string, MediaAnchors | undefined> = {};
    for (const r of list) {
      const k = cacheKey(canvasId, r.nodeId, r.url);
      const hit = anchorsCache.get(k);
      if (hit) initial[r.nodeId] = hit;
    }
    setMap(initial);
    for (const r of list) {
      if (!r.nodeId || !r.url) continue;
      if (initial[r.nodeId]) continue;
      void loadMediaAnchors(canvasId, r.nodeId, r.url).then((a) => {
        if (cancelled || !a) return;
        setMap((prev) => (prev[r.nodeId] === a ? prev : { ...prev, [r.nodeId]: a }));
      });
    }
    return () => {
      cancelled = true;
    };
  }, [canvasId, sig, enabled]);

  return map;
}

let sfxCatalogPromise: Promise<SfxCatalogResponse> | null = null;

export function loadSfxCatalog(force = false): Promise<SfxCatalogResponse> {
  if (!sfxCatalogPromise || force) {
    sfxCatalogPromise = fetchSfxCatalogApi().catch((err) => {
      sfxCatalogPromise = null;
      throw err;
    });
  }
  return sfxCatalogPromise;
}

export function useSfxCatalog(enabled: boolean): {
  catalog: SfxCatalogResponse | null;
  error: string | null;
  reload: () => void;
} {
  const [catalog, setCatalog] = useState<SfxCatalogResponse | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [tick, setTick] = useState(0);
  useEffect(() => {
    if (!enabled) return;
    let cancelled = false;
    loadSfxCatalog(tick > 0)
      .then((c) => {
        if (!cancelled) {
          setCatalog(c);
          setError(null);
        }
      })
      .catch((err: unknown) => {
        if (!cancelled) setError(err instanceof Error ? err.message : '读取内置音效库失败');
      });
    return () => {
      cancelled = true;
    };
  }, [enabled, tick]);
  return { catalog, error, reload: () => setTick((t) => t + 1) };
}
