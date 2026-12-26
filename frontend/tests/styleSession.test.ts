// @vitest-environment jsdom
import { afterEach, expect, it, vi } from 'vitest';
import type { AuthUser } from '@/lib/api';
import { useAuthStore } from '@/store/useAuthStore';
import { buildFallbackStyleRefs, registerKnownStyleMeta } from '@/store/styleReferences';
import { loadCachedStyleCards, peekStyleMentionCache } from '@/store/styleMentionCache';
import * as styles from '@/api/styles';

const login = (id: string) => useAuthStore.getState().setSession('session-' + id, { id } as AuthUser);
afterEach(() => {
  useAuthStore.getState().logout();
  vi.restoreAllMocks();
  localStorage.clear();
});

it('discards private style metadata on account changes and restores official defaults', () => {
  login('a');
  const ids = ['stl_private', 'narrative_cinema_short_film'];
  const defaults = buildFallbackStyleRefs(ids);
  const register = () => registerKnownStyleMeta(ids.map((style_id) => ({
    style_id, title: 'old private label', default_ratio: '1:1',
  })));
  register();
  expect(buildFallbackStyleRefs(ids)[0].title).toBe('old private label');
  login('b');
  expect(buildFallbackStyleRefs(ids)).toEqual(defaults);
  register();
  useAuthStore.getState().logout();
  expect(buildFallbackStyleRefs(ids)).toEqual(defaults);
});

it('rejects an old style fetch after real logout and login with the same account', async () => {
  login('a');
  let finish!: (response: styles.FetchStyleCardsResponse) => void;
  vi.spyOn(styles, 'fetchStyleCardsApi').mockImplementation(
    () => new Promise((resolve) => { finish = resolve; }),
  );
  const old = loadCachedStyleCards();
  useAuthStore.getState().logout();
  login('a');
  finish({ items: [], total: 0 });
  await expect(old).rejects.toMatchObject({ name: 'AbortError' });
  expect(styles.fetchStyleCardsApi).toHaveBeenCalledTimes(1);
  expect(peekStyleMentionCache().cards).toBeNull();
});
