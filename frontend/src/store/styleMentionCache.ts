import { fetchStyleCardsApi } from '@/api/styles';
import type { StyleCardItem } from '@/types/canvas';
import { registerKnownStyleMeta } from './styleReferences';
import { useRuntimeStore } from './useRuntimeStore';

interface Snapshot {
  revision: number;
  scope: string;
  tick: number;
  cards: StyleCardItem[] | null;
  failed: boolean;
}

const subscribers = new Set<() => void>();
let empty: Snapshot = { revision: 0, scope: '', tick: -1, cards: null, failed: false };
let snapshot = empty;
let pending: { scope: string; tick: number; result: Promise<StyleCardItem[]> } | null = null;

function currentScope(): string {
  try {
    const raw = typeof window !== 'undefined' ? window.localStorage.getItem('lumen_auth_user') : null;
    const id = raw ? JSON.parse(raw)?.id : null;
    return typeof id === 'string' && id.trim() ? id.trim() : '__anon__';
  } catch {
    return '__anon__';
  }
}

function currentTick() {
  return useRuntimeStore.getState().libraryRefreshTicks.styles;
}

export function peekStyleMentionCache(): Snapshot {
  return snapshot.scope === currentScope() && snapshot.tick === currentTick() ? snapshot : empty;
}

export function subscribeStyleMentionCache(listener: () => void) {
  subscribers.add(listener);
  return () => { subscribers.delete(listener); };
}

function publish(next: Snapshot) {
  snapshot = next;
  for (const notify of subscribers) notify();
}

export function invalidateStyleMentionCache() {
  pending = null;
  empty = { ...empty, revision: empty.revision + 1 };
  publish(empty);
}

export function loadCachedStyleCards(forceRefresh = false): Promise<StyleCardItem[]> {
  const scope = currentScope();
  const tick = currentTick();
  if (pending?.scope === scope && pending.tick === tick) return pending.result;
  // A library refresh may remove a card. A failed refresh must not make
  // the last revision selectable again.
  const cards = snapshot.scope === scope && snapshot.tick === tick ? snapshot.cards : null;
  if (!forceRefresh && cards && !snapshot.failed) {
    return Promise.resolve(cards);
  }

  // An invalidation can be followed by another request for the same user and tick.
  // Only the exact active request may update metadata, the menu or the loading state.
  const revision = empty.revision;
  const active = () => pending?.result === result && currentScope() === scope && currentTick() === tick;
  const result: Promise<StyleCardItem[]> = fetchStyleCardsApi({ scope: 'all' })
    .then((response) => {
      if (!active()) throw new DOMException('Style list superseded', 'AbortError');
      const items = Array.isArray(response.items) ? response.items : [];
      registerKnownStyleMeta(items);
      publish({ revision, scope, tick, cards: items, failed: false });
      return items;
    }, (error) => {
      if (active()) publish({ revision, scope, tick, cards, failed: true });
      throw error;
    })
    .finally(() => {
      if (pending?.result === result) pending = null;
    });
  pending = { scope, tick, result };
  if (snapshot.failed) publish({ revision, scope, tick: -1, cards, failed: false });
  return result;
}

export function warmStyleMentionCache() {
  void loadCachedStyleCards().catch(() => {});
}
