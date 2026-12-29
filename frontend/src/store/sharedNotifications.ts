import { subscribeNotificationStream } from '@/lib/api';
import type { NotificationStreamEvent } from '@/api/collaboration';

type Receiver = (event: NotificationStreamEvent) => void;

function readFrame(data: unknown): NotificationStreamEvent | null {
  if (!data || typeof data !== 'object') return null;
  const { type, unread_count, reason } = data as Partial<NotificationStreamEvent>;
  if (type !== 'notification.sync' && type !== 'notification.new' && type !== 'notification.updated') return null;
  return {
    type,
    unread_count: Number.isSafeInteger(unread_count) ? unread_count : undefined,
    reason: typeof reason === 'string' ? reason : undefined,
  };
}

// Keep one notification SSE per account across tabs. Canvas streams retain
// their own cursors. No messages, access tokens or canvas data are relayed.
export function shareNotifications(userId: string, receive: Receiver) {
  if (typeof window === 'undefined' || !window.BroadcastChannel || !navigator.locks?.request) {
    return subscribeNotificationStream(receive);
  }

  const name = 'lumen:notifications:' + userId;
  let detach: (() => void) | undefined;

  const pause = () => {
    detach?.();
    detach = undefined;
  };
  const start = () => {
    if (detach) return;
    let channel: BroadcastChannel;
    try {
      channel = new BroadcastChannel(name);
    } catch {
      detach = subscribeNotificationStream(receive);
      return;
    }

    const controller = new AbortController();
    const { signal } = controller;
    let stop: (() => void) | undefined;
    let release: (() => void) | undefined;
    channel.onmessage = event => {
      const frame = readFrame(event.data);
      if (frame && !signal.aborted && !stop) receive(frame);
    };
    detach = () => {
      controller.abort();
      channel.close();
      stop?.();
      release?.();
    };
    // Pending requests form the succession queue. Closing a follower cancels
    // its request. Closing the owner releases the lock after disconnecting.
    const own = async () => {
      if (signal.aborted) return;
      const held = new Promise<void>(resolve => { release = resolve; });
      stop = subscribeNotificationStream(event => {
        if (signal.aborted) return;
        const frame = readFrame(event);
        if (frame) channel.postMessage(frame);
        receive(event);
      });
      await held;
    };
    const fallback = () => {
      if (signal.aborted || stop) return;
      channel.close();
      stop = subscribeNotificationStream(receive);
    };
    try {
      void navigator.locks.request(name, { signal }, own).catch(fallback);
    } catch {
      fallback();
    }
  };

  const resume = () => {
    if (detach) return;
    start();
    // A restored follower may have missed frames while it had no channel.
    receive({ type: 'notification.sync' });
  };
  start();
  window.addEventListener('pagehide', pause);
  window.addEventListener('pageshow', resume);
  document.addEventListener('freeze', pause);
  document.addEventListener('resume', resume);
  return () => {
    window.removeEventListener('pagehide', pause);
    window.removeEventListener('pageshow', resume);
    document.removeEventListener('freeze', pause);
    document.removeEventListener('resume', resume);
    pause();
  };
}
