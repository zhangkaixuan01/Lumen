// @vitest-environment jsdom
import { afterEach, expect, it, vi } from 'vitest';
import * as api from '@/lib/api';
import { shareNotifications } from '@/store/sharedNotifications';

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

it('shares only notification metadata and keeps each account and lifecycle separate', async () => {
  const live = new Set<Channel>();
  class Channel {
    onmessage?: (event: { data: unknown }) => void;
    constructor(public name: string) { live.add(this); }
    close() { live.delete(this); }
    postMessage(data: unknown) {
      for (const ch of live) if (ch !== this && ch.name === this.name) ch.onmessage?.({ data });
    }
  }
  const held = new Set<string>();
  vi.stubGlobal('BroadcastChannel', Channel);
  vi.stubGlobal('navigator', {
    locks: { async request(name: string, _options: unknown, own: () => Promise<void>) {
      if (held.has(name)) return;
      held.add(name);
      await own();
      held.delete(name);
    } },
  });
  const stop = vi.fn();
  const open = vi.spyOn(api, 'subscribeNotificationStream').mockReturnValue(stop);
  const follower = vi.fn(), other = vi.fn(), owner = vi.fn();
  const off = [shareNotifications('one', owner), shareNotifications('one', follower), shareNotifications('two', other)];
  try {
    expect(open).toHaveBeenCalledTimes(2);
    const event = { type: 'notification.new' as const, unread_count: 3, reason: 'team_invited', body: 'private' };
    const send = open.mock.calls[0][0];
    send(event);
    expect(follower).toHaveBeenCalledWith({ type: event.type, unread_count: 3, reason: event.reason });
    expect(other).not.toHaveBeenCalled();
    document.dispatchEvent(new Event('freeze'));
    await vi.waitFor(() => expect(held.size).toBe(0));
    send(event);
    expect(follower).toHaveBeenCalledTimes(1);
    expect(stop).toHaveBeenCalledTimes(2);
    expect(live.size).toBe(0);
    document.dispatchEvent(new Event('resume'));
    expect(open).toHaveBeenCalledTimes(4);
    expect(follower).toHaveBeenLastCalledWith({ type: 'notification.sync' });
  } finally {
    off.forEach(unsub => unsub());
  }
  expect(live.size).toBe(0);
});

it('continues using a local stream if Web Locks are denied', async () => {
  const close = vi.fn(), stop = vi.fn();
  vi.stubGlobal('BroadcastChannel', class { close = close; });
  vi.stubGlobal('navigator', { locks: { request: async () => { throw Error('denied'); } } });
  const open = vi.spyOn(api, 'subscribeNotificationStream').mockReturnValue(stop);
  const off = shareNotifications('u', vi.fn());
  await Promise.resolve();
  off();
  expect(open).toHaveBeenCalledOnce();
  expect(stop).toHaveBeenCalledOnce();
  expect(close).toHaveBeenCalled();
});
