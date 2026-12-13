import { create, type StoreApi, type UseBoundStore } from 'zustand';
import {
  fetchNotificationsApi,
  fetchUnreadNotificationCountApi,
  markAllNotificationsReadApi,
  markNotificationReadApi,
  resolveEditRequestApi,
  subscribeNotificationStream,
} from '@/lib/api';
import { getOrCreateDevSingleton } from '@/store/devSingleton';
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

const notifBag = getOrCreateDevSingleton<{
  activeStreamUnsub: (() => void) | null;
  activeStreamUserId: string | null;
  activeStreamGeneration: number;
  streamSubscribers: number;
  notifMutationSeq: number;
  inFlightMutations: number;
  pendingTrailingRefresh: boolean;
  pendingTrailingRefreshGen: number;
}>('useNotificationStore:streamBag', () => ({
  activeStreamUnsub: null,
  activeStreamUserId: null,
  activeStreamGeneration: 0,
  streamSubscribers: 0,
  notifMutationSeq: 0,
  inFlightMutations: 0,
  pendingTrailingRefresh: false,
  pendingTrailingRefreshGen: 0,
}));

function stopSingletonStream() {
  notifBag.activeStreamGeneration += 1;
  notifBag.inFlightMutations = 0;
  notifBag.pendingTrailingRefresh = false;
  if (notifBag.activeStreamUnsub) {
    notifBag.activeStreamUnsub();
    notifBag.activeStreamUnsub = null;
  }
  notifBag.activeStreamUserId = null;
  notifBag.streamSubscribers = 0;
}

export const useNotificationStore: UseBoundStore<StoreApi<NotificationStoreState>> =
  getOrCreateDevSingleton('useNotificationStore', () =>
    create<NotificationStoreState>()((set, get) => {
      const runRefreshNotifications = async (
        isTrailingRetry: boolean,
      ): Promise<NotificationItem[]> => {
        const genAtStart = notifBag.activeStreamGeneration;
        const hadInFlightAtStart = notifBag.inFlightMutations > 0;
        const mutSeqAtStart = notifBag.notifMutationSeq;
        const isInitial = get().items.length === 0;
        if (isInitial) {
          set({ loading: true });
        }
        try {
          const [listRes, countRes] = await Promise.all([
            fetchNotificationsApi(40),
            fetchUnreadNotificationCountApi().catch(() => null),
          ]);
          if (notifBag.activeStreamGeneration !== genAtStart) {
            return get().items;
          }
          if (
            notifBag.notifMutationSeq !== mutSeqAtStart ||
            hadInFlightAtStart ||
            notifBag.inFlightMutations > 0
          ) {
            if (get().loading) {
              set({ loading: false });
            }
            if (!isTrailingRetry) {
              if (notifBag.inFlightMutations > 0) {
                notifBag.pendingTrailingRefresh = true;
                notifBag.pendingTrailingRefreshGen = genAtStart;
              } else if (!notifBag.pendingTrailingRefresh) {
                notifBag.pendingTrailingRefresh = true;
                notifBag.pendingTrailingRefreshGen = genAtStart;
                return await Promise.resolve().then(() => {
                  if (
                    !notifBag.pendingTrailingRefresh ||
                    notifBag.activeStreamGeneration !== genAtStart
                  ) {
                    return get().items;
                  }
                  notifBag.pendingTrailingRefresh = false;
                  return runRefreshNotifications(true);
                });
              }
            }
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
          if (notifBag.activeStreamGeneration === genAtStart) {
            set({ loading: false });
          }
          return get().items;
        }
      };

      const flushTrailingRefreshIfReady = (gen: number) => {
        if (
          notifBag.inFlightMutations === 0 &&
          notifBag.pendingTrailingRefresh &&
          notifBag.activeStreamGeneration === gen &&
          notifBag.pendingTrailingRefreshGen === gen
        ) {
          notifBag.pendingTrailingRefresh = false;
          void Promise.resolve().then(() => {
            if (notifBag.activeStreamGeneration !== gen) return;
            void runRefreshNotifications(true);
          });
        }
      };

      return {
      items: [],
      unreadCount: 0,
      loading: false,
      bellOpen: false,
      resolvingIds: {},

      setBellOpen: (open) => set({ bellOpen: open }),

      startNotificationStream: (userId) => {
        if (!userId) return () => {};

        if (notifBag.activeStreamUserId && notifBag.activeStreamUserId !== userId) {
          stopSingletonStream();
        }

        if (!notifBag.activeStreamUnsub) {
          notifBag.activeStreamGeneration += 1;
          const streamGen = notifBag.activeStreamGeneration;
          notifBag.activeStreamUserId = userId;
          notifBag.streamSubscribers = 0;
          void get().refreshNotifications();

          notifBag.activeStreamUnsub = subscribeNotificationStream((evt) => {
            if (notifBag.activeStreamGeneration !== streamGen) return;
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
                    if (notifBag.activeStreamGeneration !== streamGen) return;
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
                    if (notifBag.activeStreamGeneration !== streamGen) return;
                    if (nextUnread > prevUnread) {
                      useRuntimeStore.getState().showToast('收到新的协作通知', 'info');
                    }
                  });
              }
            }
          });
        }

        const subGeneration = notifBag.activeStreamGeneration;
        notifBag.streamSubscribers += 1;

        let released = false;
        return () => {
          if (released) return;
          released = true;
          // Ignore stale cleanup from a previous account/generation so it cannot close the new stream
          if (notifBag.activeStreamGeneration !== subGeneration) return;
          notifBag.streamSubscribers = Math.max(0, notifBag.streamSubscribers - 1);
          if (notifBag.streamSubscribers === 0) {
            stopSingletonStream();
          }
        };
      },

      refreshNotifications: () => runRefreshNotifications(false),

      refreshUnreadCount: async () => {
        const genAtStart = notifBag.activeStreamGeneration;
        const hadInFlightAtStart = notifBag.inFlightMutations > 0;
        const mutSeqAtStart = notifBag.notifMutationSeq;
        try {
          const res = await fetchUnreadNotificationCountApi();
          if (
            notifBag.activeStreamGeneration !== genAtStart ||
            hadInFlightAtStart ||
            notifBag.inFlightMutations > 0 ||
            notifBag.notifMutationSeq !== mutSeqAtStart
          ) {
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
        const gen = notifBag.activeStreamGeneration;
        notifBag.notifMutationSeq += 1;
        notifBag.inFlightMutations += 1;
        const target = get().items.find((n) => n.id === id);
        const wasUnread = Boolean(target && !target.is_read);
        if (target) {
          set((s) => ({
            items: s.items.map((n) => (n.id === id ? { ...n, is_read: true } : n)),
            unreadCount: wasUnread ? Math.max(0, s.unreadCount - 1) : s.unreadCount,
          }));
        }
        try {
          await markNotificationReadApi(id).catch(() => {});
        } finally {
          if (notifBag.activeStreamGeneration === gen) {
            notifBag.inFlightMutations = Math.max(0, notifBag.inFlightMutations - 1);
            flushTrailingRefreshIfReady(gen);
          }
        }
      },

      markAllRead: async () => {
        const gen = notifBag.activeStreamGeneration;
        notifBag.notifMutationSeq += 1;
        notifBag.inFlightMutations += 1;
        set((s) => ({
          items: s.items.map((n) => (n.is_read ? n : { ...n, is_read: true })),
          unreadCount: 0,
        }));
        try {
          await markAllNotificationsReadApi().catch(() => {});
        } finally {
          if (notifBag.activeStreamGeneration === gen) {
            notifBag.inFlightMutations = Math.max(0, notifBag.inFlightMutations - 1);
            flushTrailingRefreshIfReady(gen);
          }
        }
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
          const gen = notifBag.activeStreamGeneration;
          notifBag.notifMutationSeq += 1;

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
            notifBag.inFlightMutations += 1;
            void markNotificationReadApi(notificationId)
              .catch(() => {})
              .finally(() => {
                if (notifBag.activeStreamGeneration === gen) {
                  notifBag.inFlightMutations = Math.max(0, notifBag.inFlightMutations - 1);
                  flushTrailingRefreshIfReady(gen);
                }
              });
          } else {
            flushTrailingRefreshIfReady(gen);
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
        notifBag.notifMutationSeq += 1;
        stopSingletonStream();
        set({
          items: [],
          unreadCount: 0,
          loading: false,
          bellOpen: false,
          resolvingIds: {},
        });
      },
      };
    }),
  );
