import { create } from 'zustand';
import {
  fetchNotificationsApi,
  fetchUnreadNotificationCountApi,
  markAllNotificationsReadApi,
  markNotificationReadApi,
  resolveEditRequestApi,
  subscribeNotificationStream,
} from '@/lib/api';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import type { NotificationItem } from '@/types/canvas';

interface NotificationStoreState {
  items: NotificationItem[];
  unreadCount: number;
  loading: boolean;
  bellOpen: boolean;
  resolvingIds: Record<string, boolean>;

  setBellOpen: (open: boolean) => void;
  startNotificationStream: (userId: string) => () => void;
  refreshNotifications: () => Promise<NotificationItem[]>;
  refreshUnreadCount: () => Promise<number>;
  markRead: (id: string) => Promise<void>;
  markAllRead: () => Promise<void>;
  resolveRequestInline: (
    notificationId: string,
    requestId: string,
    action: 'approve' | 'reject',
    grantScope?: 'canvas' | 'folder',
  ) => Promise<void>;
  resetNotifications: () => void;
}

let activeStreamUnsub: (() => void) | null = null;
let activeStreamUserId: string | null = null;
let activeStreamGeneration = 0;
let streamSubscribers = 0;

function stopSingletonStream() {
  activeStreamGeneration += 1;
  if (activeStreamUnsub) {
    activeStreamUnsub();
    activeStreamUnsub = null;
  }
  activeStreamUserId = null;
  streamSubscribers = 0;
}

export const useNotificationStore = create<NotificationStoreState>()((set, get) => ({
  items: [],
  unreadCount: 0,
  loading: false,
  bellOpen: false,
  resolvingIds: {},

  setBellOpen: (open) => set({ bellOpen: open }),

  startNotificationStream: (userId) => {
    if (!userId) return () => {};

    if (activeStreamUserId && activeStreamUserId !== userId) {
      stopSingletonStream();
    }

    if (!activeStreamUnsub) {
      activeStreamGeneration += 1;
      const streamGen = activeStreamGeneration;
      activeStreamUserId = userId;
      streamSubscribers = 0;
      void get().refreshNotifications();

      activeStreamUnsub = subscribeNotificationStream((evt) => {
        if (activeStreamGeneration !== streamGen) return;
        if (evt.type === 'notification.sync') {
          if (typeof evt.unread_count === 'number') {
            set({ unreadCount: Math.max(0, evt.unread_count) });
          }
          return;
        }

        if (evt.type === 'notification.updated' || evt.type === 'notification.new') {
          const prevUnread = get().unreadCount;
          const prevKnownIds = new Set(get().items.map((n) => n.id));
          if (get().bellOpen || evt.type === 'notification.new') {
            void get()
              .refreshNotifications()
              .then((latestItems) => {
                if (activeStreamGeneration !== streamGen) return;
                const nextUnread = get().unreadCount;
                if (nextUnread > prevUnread || evt.type === 'notification.new') {
                  const newestUnread =
                    latestItems.find((n) => !n.is_read && !prevKnownIds.has(n.id)) ??
                    latestItems.find((n) => !n.is_read);
                  if (newestUnread?.title) {
                    useRuntimeStore.getState().showToast(newestUnread.title, 'info');
                  } else if (nextUnread > prevUnread) {
                    useRuntimeStore.getState().showToast('收到新的协作通知', 'info');
                  }
                }
              });
          } else {
            void get()
              .refreshUnreadCount()
              .then((nextUnread) => {
                if (activeStreamGeneration !== streamGen) return;
                if (nextUnread > prevUnread) {
                  useRuntimeStore.getState().showToast('收到新的协作通知', 'info');
                }
              });
          }
        }
      });
    }

    const subGeneration = activeStreamGeneration;
    streamSubscribers += 1;

    let released = false;
    return () => {
      if (released) return;
      released = true;
      // Ignore stale cleanup from a previous account/generation so it cannot close the new stream
      if (activeStreamGeneration !== subGeneration) return;
      streamSubscribers = Math.max(0, streamSubscribers - 1);
      if (streamSubscribers === 0) {
        stopSingletonStream();
      }
    };
  },

  refreshNotifications: async () => {
    const genAtStart = activeStreamGeneration;
    const isInitial = get().items.length === 0;
    if (isInitial) {
      set({ loading: true });
    }
    try {
      const [listRes, countRes] = await Promise.all([
        fetchNotificationsApi(40),
        fetchUnreadNotificationCountApi().catch(() => null),
      ]);
      if (activeStreamGeneration !== genAtStart) {
        return get().items;
      }
      const items = listRes.items ?? [];
      const computedUnread = items.filter((n) => !n.is_read).length;
      const unreadCount =
        typeof countRes?.unread_count === 'number'
          ? countRes.unread_count
          : typeof listRes.unread_count === 'number'
            ? listRes.unread_count
            : computedUnread;
      set({
        items,
        unreadCount: Math.max(0, unreadCount),
        loading: false,
      });
      return items;
    } catch {
      if (activeStreamGeneration === genAtStart) {
        set({ loading: false });
      }
      return get().items;
    }
  },

  refreshUnreadCount: async () => {
    const genAtStart = activeStreamGeneration;
    try {
      const res = await fetchUnreadNotificationCountApi();
      if (activeStreamGeneration !== genAtStart) {
        return get().unreadCount;
      }
      const next = Math.max(0, Number(res.unread_count ?? 0) || 0);
      set({ unreadCount: next });
      return next;
    } catch {
      return get().unreadCount;
    }
  },

  markRead: async (id) => {
    if (!id) return;
    const target = get().items.find((n) => n.id === id);
    const wasUnread = Boolean(target && !target.is_read);
    if (target) {
      set((s) => ({
        items: s.items.map((n) => (n.id === id ? { ...n, is_read: true } : n)),
        unreadCount: wasUnread ? Math.max(0, s.unreadCount - 1) : s.unreadCount,
      }));
    }
    await markNotificationReadApi(id).catch(() => {});
  },

  markAllRead: async () => {
    set((s) => ({
      items: s.items.map((n) => (n.is_read ? n : { ...n, is_read: true })),
      unreadCount: 0,
    }));
    await markAllNotificationsReadApi().catch(() => {});
  },

  resolveRequestInline: async (notificationId, requestId, action, grantScope) => {
    if (!requestId) return;
    const key = notificationId || requestId;
    if (get().resolvingIds[key]) return;

    set((s) => ({
      resolvingIds: { ...s.resolvingIds, [key]: true },
    }));

    try {
      const res = await resolveEditRequestApi(requestId, {
        action,
        ...(grantScope ? { grant_scope: grantScope } : {}),
      });
      const nextStatus = action === 'approve' ? 'approved' : 'rejected';

      let decremented = 0;
      set((s) => {
        const nextItems = s.items.map((item) => {
          const matchesId = item.id === notificationId;
          const matchesReq = String(item.payload?.request_id ?? '') === requestId;
          if (!matchesId && !matchesReq) return item;
          if (!item.is_read) {
            decremented += 1;
          }
          const effectiveScope =
            res.grant_scope ??
            grantScope ??
            (item.payload?.resource_type === 'folder' ? 'folder' : 'canvas');
          return {
            ...item,
            is_read: true,
            payload: {
              ...item.payload,
              request_status: nextStatus,
              grant_scope: effectiveScope,
            },
          };
        });
        const nextResolving = { ...s.resolvingIds };
        delete nextResolving[key];
        return {
          items: nextItems,
          unreadCount: Math.max(0, s.unreadCount - decremented),
          resolvingIds: nextResolving,
        };
      });

      if (notificationId) {
        void markNotificationReadApi(notificationId).catch(() => {});
      }
      if (typeof window !== 'undefined') {
        window.dispatchEvent(
          new CustomEvent('lumen:permissions-updated', {
            detail: { request_id: requestId, action, grant_scope: grantScope },
          }),
        );
      }
    } catch (err) {
      set((s) => {
        const nextResolving = { ...s.resolvingIds };
        delete nextResolving[key];
        return { resolvingIds: nextResolving };
      });
      throw err;
    }
  },

  resetNotifications: () => {
    stopSingletonStream();
    set({
      items: [],
      unreadCount: 0,
      loading: false,
      bellOpen: false,
      resolvingIds: {},
    });
  },
}));
