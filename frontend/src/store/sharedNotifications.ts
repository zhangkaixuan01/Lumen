import { electStream } from '@/api/streamElection';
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
  if (typeof window === 'undefined' || !window.BroadcastChannel) {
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
    let resign: (() => void) | undefined;
    channel.onmessage = event => {
      const frame = readFrame(event.data);
      if (frame && !signal.aborted && !stop) receive(frame);
    };
    detach = () => {
      controller.abort();
      channel.close();
      stop?.();
      release?.();
      resign?.();
    };
    // Pending requests form the succession queue. Closing a follower cancels
    // its request. Closing the owner releases the lock after disconnecting.
    const open = () => {
      if (signal.aborted || stop) return;
      stop = subscribeNotificationStream(event => {
        if (signal.aborted) return;
        const frame = readFrame(event);
        if (frame) channel.postMessage(frame);
        receive(event);
      });
    };
    const own = async () => {
      if (signal.aborted) return;
      open();
      await new Promise<void>(resolve => { release = resolve; });
    };
    const fallback = () => {
      if (signal.aborted || stop) return;
      resign = electStream(name, 1, elected => {
        if (elected) open();
        else {
          stop?.();
          stop = undefined;
        }
      });
      if (!resign) {
        channel.close();
        stop = subscribeNotificationStream(receive);
      }
    };
    try {
      if (navigator.locks?.request) void navigator.locks.request(name, { signal }, own).catch(fallback);
      else fallback();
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
