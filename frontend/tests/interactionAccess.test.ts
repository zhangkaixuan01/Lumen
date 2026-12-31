// @vitest-environment jsdom
import { act, createElement, useState } from 'react';
import { createRoot } from 'react-dom/client';
import { afterEach, expect, it, vi } from 'vitest';
import { SegmentedControl } from '@/components/ui/Controls';
import { useModalFocus } from '@/hooks/useDialogFocus';
import { motionDuration, scrollBehavior } from '@/lib/motion';
import {
  clearTabDrafts, getHomeFiles, guestHomeKey, readGuestDraft, saveGuestDraft, setHomeFiles,
} from '@/store/tabDrafts';

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  clearTabDrafts();
});

it('stores only recoverable guest fields, distinguishes cancelled and queued, and expires files with text', () => {
  const file = new File(['private bytes'], 'station.png');
  const draft = {
    prompt: '保留雨声', fileNames: [file.name], importOnly: true, generationMode: 'manual' as const,
    uploadedFiles: [file], signedUrl: 'https://example.invalid/signed', token: 'not-for-storage',
    styleRefs: [{ title: 'private' }],
  };
  setHomeFiles(guestHomeKey, [file]);
  saveGuestDraft(draft, true);
  const stored = JSON.parse(sessionStorage.getItem(guestHomeKey)!);
  expect(stored.value).toEqual({
    prompt: draft.prompt, fileNames: [file.name], generationMode: 'manual', importOnly: true, queued: true,
  });
  expect(readGuestDraft(true)?.importOnly).toBe(true);
  saveGuestDraft(draft, false);
  expect(readGuestDraft(true)).toBeNull();
  expect(readGuestDraft()?.prompt).toBe(draft.prompt);
  expect(getHomeFiles(guestHomeKey)).toEqual([file]);
  vi.spyOn(Date, 'now').mockReturnValue(Date.now() + 12 * 3_600_000);
  expect(readGuestDraft()).toBeNull();
  expect(getHomeFiles(guestHomeKey)).toHaveLength(0);
  expect(sessionStorage.getItem(guestHomeKey)).toBeNull();
});

it('never treats malformed records or cleared guest sessions as a pending action', () => {
  for (const value of [
    { prompt: 'draft', fileNames: [null], queued: true },
    { prompt: 'draft', fileNames: [], queued: 'yes' },
    { prompt: ' ', fileNames: [], queued: true },
  ]) {
    sessionStorage.setItem(guestHomeKey, JSON.stringify({ at: Date.now(), value }));
    expect(readGuestDraft(true)).toBeNull();
  }
  saveGuestDraft({ prompt: 'guest', importOnly: false, fileNames: [] }, true);
  clearTabDrafts();
  expect(readGuestDraft()).toBeNull();
  expect(sessionStorage.getItem(guestHomeKey)).toBeNull();
});

it('still recovers in memory if the browser denies session storage', () => {
  vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => { throw Error('quota'); });
  saveGuestDraft({ prompt: '备用稿', fileNames: [], importOnly: false }, true);
  expect(readGuestDraft(true)?.prompt).toBe('备用稿');
  saveGuestDraft({ prompt: '', fileNames: [], importOnly: false }, false);
  expect(readGuestDraft()).toBeNull();
});

it('samples motion preference for every new navigation', () => {
  let reduce = false;
  vi.stubGlobal('matchMedia', () => ({ matches: reduce }));
  expect(motionDuration(240)).toBe(240);
  expect(scrollBehavior()).toBe('smooth');
  reduce = true;
  expect(motionDuration(240)).toBe(0);
  expect(scrollBehavior()).toBe('instant');
  reduce = false;
  expect(motionDuration(240)).toBe(240);
});

it('returns focus and releases modal ownership before the closing panel unmounts', () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const trigger = document.body.appendChild(document.createElement('button'));
  const container = document.body.appendChild(document.createElement('div'));
  const root = createRoot(container);
  function Panel({ open }: { open: boolean }) {
    return createElement('div', useModalFocus(open));
  }
  const render = (open: boolean) => act(() => root.render(createElement(Panel, { open })));
  try {
    trigger.focus();
    render(true);
    const panel = container.querySelector<HTMLElement>('[role="dialog"]')!;
    expect(document.activeElement).toBe(panel);
    expect(panel.getAttribute('aria-modal')).toBe('true');
    // jsdom accepts React's attempt to refocus an inert element after a commit.
    // Match the browser's focus behavior for this panel during its exit.
    const focus = panel.focus.bind(panel);
    vi.spyOn(panel, 'focus').mockImplementation((opts) => {
      if (!panel.hasAttribute('inert')) focus(opts);
    });
    render(false);
    expect(panel.isConnected).toBe(true);
    expect(panel.hasAttribute('inert')).toBe(true);
    expect(panel.matches('[aria-modal="true"]')).toBe(false);
    expect(document.activeElement).toBe(trigger);
    render(true);
    expect(panel.hasAttribute('inert')).toBe(false);
    expect(panel.getAttribute('aria-modal')).toBe('true');
    expect(document.activeElement).toBe(panel);
  } finally {
    act(() => root.unmount());
    container.remove();
    trigger.remove();
  }
});

it.each(['tabs', 'radio'] as const)('skips disabled %s and never changes choices while composing', kind => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const changed = vi.fn();
  const container = document.body.appendChild(document.createElement('div'));
  const root = createRoot(container);
  function Group() {
    const [value, set] = useState('a');
    return createElement(SegmentedControl<string>, {
      value, kind, ariaLabel: 'group',
      options: ['a', 'b', 'c'].map(value => ({ value, label: value, disabled: value === 'b' })),
      onChange: next => { changed(next); set(next); },
    });
  }
  const key = (key: string, isComposing = false) => act(() => {
    document.activeElement!.dispatchEvent(new KeyboardEvent('keydown', { key, isComposing, bubbles: true }));
  });
  try {
    act(() => root.render(createElement(Group)));
    const [a, b, c] = container.querySelectorAll('button');
    expect([a.tabIndex, b.tabIndex, c.tabIndex]).toEqual([0, -1, -1]);
    act(() => a.focus());
    key('ArrowRight', true);
    expect(document.activeElement).toBe(a);
    key('ArrowRight');
    expect(document.activeElement).toBe(c);
    expect(changed).toHaveBeenCalledTimes(kind === 'radio' ? 1 : 0);
    if (kind === 'radio') {
      expect(c.getAttribute('aria-checked')).toBe('true');
      expect(c.tabIndex).toBe(0);
      key('ArrowDown');
    } else {
      expect(a.getAttribute('aria-selected')).toBe('true');
      expect([a.tabIndex, c.tabIndex]).toEqual([-1, 0]);
      key('ArrowRight');
    }
    expect(document.activeElement).toBe(a);
  } finally {
    act(() => root.unmount());
    container.remove();
  }
});
