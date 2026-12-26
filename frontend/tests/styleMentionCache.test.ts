// @vitest-environment jsdom
import { act, createElement } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { fetchStyleCardsApi, type FetchStyleCardsResponse } from '@/api/styles';
import {
  invalidateStyleMentionCache, loadCachedStyleCards, peekStyleMentionCache, subscribeStyleMentionCache,
  warmStyleMentionCache,
} from '@/store/styleMentionCache';
import { StyleMentionMenu } from '@/components/common/StyleMentionMenu';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import type { StyleCardItem } from '@/types/canvas';

const register = vi.hoisted(() => vi.fn());
vi.mock('@/api/styles', () => ({ fetchStyleCardsApi: vi.fn() }));
vi.mock('@/store/styleReferences', () => ({ registerKnownStyleMeta: register }));
vi.mock('@/store/useRuntimeStore', async () => {
  const { create } = await import('zustand');
  return {
    useRuntimeStore: create(() => ({ libraryRefreshTicks: { styles: 0 } })),
  };
});

function request() {
  let resolve!: (res: FetchStyleCardsResponse) => void;
  let reject!: (error: Error) => void;
  const result = new Promise<FetchStyleCardsResponse>((yes, no) => { resolve = yes; reject = no; });
  vi.mocked(fetchStyleCardsApi).mockReturnValueOnce(result);
  return {
    finish: (title: string) => resolve({
      items: [{ style_id: title, title, kind: 'style', space_type: 'personal' } as StyleCardItem],
      total: 1,
    }),
    fail: () => reject(new Error('offline')),
  };
}

const originalScroll = HTMLElement.prototype.scrollIntoView;
let root: Root;
let host: HTMLDivElement;
function menu(open = true) {
  root.render(createElement(StyleMentionMenu, { open, query: '', onSelect: vi.fn(), onDismiss: vi.fn() }));
}

function refresh() {
  useRuntimeStore.setState((s) => ({
    libraryRefreshTicks: { ...s.libraryRefreshTicks, styles: s.libraryRefreshTicks.styles + 1 },
  }));
}

beforeEach(() => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  localStorage.setItem('lumen_auth_user', JSON.stringify({ id: 'a' }));
  HTMLElement.prototype.scrollIntoView = vi.fn();
  host = document.createElement('div');
  root = createRoot(host);
});
afterEach(() => {
  act(() => root.unmount());
  invalidateStyleMentionCache();
  localStorage.clear();
  HTMLElement.prototype.scrollIntoView = originalScroll;
  vi.resetAllMocks();
  vi.unstubAllGlobals();
});

it('does not let an invalidated response overwrite a newer list for the same account', async () => {
  const old = request();
  const current = request();
  warmStyleMentionCache();
  invalidateStyleMentionCache();
  const latest = loadCachedStyleCards();
  expect(loadCachedStyleCards()).toBe(latest);
  current.finish('latest');
  await latest;
  old.finish('obsolete');
  await Promise.resolve();
  expect((await loadCachedStyleCards())[0].title).toBe('latest');
  expect(register).toHaveBeenCalledTimes(1);
  expect(fetchStyleCardsApi).toHaveBeenCalledTimes(2);
});

it('refreshes a mounted menu without a tick change, including after an account switch', async () => {
  const old = request();
  const current = request();
  await act(async () => menu());
  await act(async () => {
    localStorage.setItem('lumen_auth_user', JSON.stringify({ id: 'b' }));
    invalidateStyleMentionCache();
  });
  expect(fetchStyleCardsApi).toHaveBeenCalledTimes(2);
  await act(async () => old.finish('obsolete'));
  expect(host.textContent).toContain('正在加载');
  expect(host.textContent).not.toContain('obsolete');
  await act(async () => current.finish('latest'));
  expect(host.textContent).toContain('latest');
  expect(register).toHaveBeenCalledTimes(1);
});

it('starts a new request on a tick change and ignores an older failure', async () => {
  const old = request();
  const current = request();
  await act(async () => menu());
  await act(async () => refresh());
  await act(async () => old.fail());
  expect(host.textContent).toContain('正在加载');
  await act(async () => current.finish('latest'));
  expect(host.textContent).toContain('latest');
  expect(fetchStyleCardsApi).toHaveBeenCalledTimes(2);
});

it('coalesces a save with invalidation, retries on reopen, and detaches on unmount', async () => {
  const old = request();
  const current = request();
  await act(async () => menu());
  await act(async () => { refresh(); invalidateStyleMentionCache(); });
  await act(async () => old.finish('obsolete'));
  await act(async () => current.fail());
  expect(host.textContent).toContain('未找到');
  expect(fetchStyleCardsApi).toHaveBeenCalledTimes(2);
  await act(async () => menu(false));
  const retry = request();
  await act(async () => menu());
  expect(host.textContent).toContain('正在加载');
  await act(async () => root.render(null));
  await act(async () => retry.finish('retried'));
  expect(host.textContent).toBe('');
  expect((await loadCachedStyleCards())[0].title).toBe('retried');
  expect(register).toHaveBeenCalledTimes(1);
});

it('discards a response after logout even if the same user logs in before it settles', async () => {
  const old = request();
  const result = loadCachedStyleCards();
  localStorage.removeItem('lumen_auth_user');
  invalidateStyleMentionCache();
  localStorage.setItem('lumen_auth_user', JSON.stringify({ id: 'a' }));
  const notify = vi.fn();
  const detach = subscribeStyleMentionCache(notify);
  try {
    old.finish('obsolete');
    await expect(result).rejects.toMatchObject({ name: 'AbortError' });
    expect(peekStyleMentionCache().cards).toBeNull();
    expect(register).not.toHaveBeenCalled();
    expect(notify).not.toHaveBeenCalled();
  } finally {
    detach();
  }
});

it('does not publish a warmup that finishes after an unobserved refresh or user change', async () => {
  for (const change of [refresh, () => localStorage.setItem('lumen_auth_user', JSON.stringify({ id: 'b' }))]) {
    const old = request();
    const result = loadCachedStyleCards();
    change();
    old.finish('obsolete');
    await expect(result).rejects.toMatchObject({ name: 'AbortError' });
    expect(register).not.toHaveBeenCalled();
  }
});

it('cannot select a stale card when a newer library revision is loading or fails', async () => {
  const first = request();
  const next = request();
  await act(async () => menu());
  await act(async () => first.finish('removed'));
  expect(host.textContent).toContain('removed');
  await act(async () => refresh());
  expect(host.textContent).not.toContain('removed');
  expect(host.textContent).toContain('正在加载');
  await act(async () => next.fail());
  expect(host.querySelector('[role=option]')).toBeNull();
  expect(host.textContent).not.toContain('正在加载');
});
