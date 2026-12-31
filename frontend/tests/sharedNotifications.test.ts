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

it('elects one fallback owner, expires crashed peers and cancels waiters without leaking tickets', async () => {
  const { electStream } = await import('@/api/streamElection');
  vi.useFakeTimers();
  const live = new Set<Channel>();
  const messages: unknown[] = [];
  class Channel {
    onmessage?: (event: { data: unknown }) => void;
    constructor(public name: string) { live.add(this); }
    close() { live.delete(this); }
    postMessage(data: unknown) {
      messages.push(data);
      for (const ch of live) if (ch !== this && ch.name === this.name) ch.onmessage?.({ data });
    }
  }
  vi.stubGlobal('BroadcastChannel', Channel);
  const first = vi.fn(), other = vi.fn(), next = vi.fn(), rotate = vi.fn(), aborted = vi.fn();
  try {
    const leave = electStream('canvas', 1, first, rotate)!;
    vi.advanceTimersByTime(100);
    const stop = electStream('other', 1, other)!;
    const close = electStream('canvas', 1, next)!;
    electStream('canvas', 1, aborted)!();
    vi.advanceTimersByTime(3600);
    expect(first).toHaveBeenCalledWith(true, false);
    expect(other).toHaveBeenCalledWith(true, false);
    expect(rotate).toHaveBeenCalledOnce();
    expect(next).not.toHaveBeenCalled();
    expect(aborted).not.toHaveBeenCalled();
    leave();
    expect(next).toHaveBeenCalledWith(true, true);
    const channel = [...live].find(c => c.name.endsWith(':canvas'))!;
    channel.onmessage?.({ data: { ticket: '0000000000001-older', kind: 'live' } });
    expect(next).toHaveBeenLastCalledWith(false, true);
    vi.advanceTimersByTime(19_000);
    expect(next).toHaveBeenLastCalledWith(true, true);
    for (const msg of messages) expect(Object.keys(msg as object).sort()).toEqual(['kind', 'ticket']);
    close();
    stop();
    expect(live.size).toBe(0);
    expect(vi.getTimerCount()).toBe(0);
  } finally {
    vi.useRealTimers();
  }
});
