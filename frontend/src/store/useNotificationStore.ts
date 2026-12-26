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
      let listSequence = 0;
      let countSequence = 0;

      const deferRefresh = (generation: number) => {
        notifBag.pendingTrailingRefresh = true;
        notifBag.pendingTrailingRefreshGen = generation;
      };

      const runRefreshNotifications = async (): Promise<NotificationItem[]> => {
        const generation = notifBag.activeStreamGeneration;
        if (notifBag.inFlightMutations > 0) {
          deferRefresh(generation);
          return get().items;
        }
        const mutation = notifBag.notifMutationSeq;
        const request = ++listSequence;
        const countRequest = ++countSequence;
        const current = () => generation === notifBag.activeStreamGeneration && request === listSequence;
        if (!get().items.length) set({ loading: true });
        try {
          const list = await fetchNotificationsApi(40);
          if (!current()) return get().items;
          // Current servers include the total, even for a truncated first page.
          const items = list.items ?? [];
          const count = list.unread_count ??
            (await fetchUnreadNotificationCountApi().catch(() => null))?.unread_count ??
            items.filter((n) => !n.is_read).length;
          if (!current()) return get().items;
          if (mutation !== notifBag.notifMutationSeq) {
            if (notifBag.inFlightMutations > 0) {
              deferRefresh(generation);
              return get().items;
            }
            return runRefreshNotifications();
          }
          set({ items, ...(countRequest === countSequence ? { unreadCount: Math.max(0, count) } : {}) });
          return items;
        } catch {
          return get().items;
        } finally {
          if (current() && get().loading) set({ loading: false });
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
            void runRefreshNotifications();
          });
        }
      };

      const markRead = async (id?: string) => {
        const gen = notifBag.activeStreamGeneration;
        notifBag.notifMutationSeq++;
        notifBag.inFlightMutations++;
        try {
          if (id) await markNotificationReadApi(id);
          else await markAllNotificationsReadApi();
          if (notifBag.activeStreamGeneration !== gen) return;
          set((state) => {
            const decrease = Number(state.items.some((item) => item.id === id && !item.is_read));
            return {
              items: state.items.map((item) => item.is_read || (id && item.id !== id)
                ? item : { ...item, is_read: true }),
              unreadCount: id ? Math.max(0, state.unreadCount - decrease) : 0,
            };
          });
        } catch {
          if (notifBag.activeStreamGeneration !== gen) return;
          // A lost acknowledgement can still mean the write committed.
          deferRefresh(gen);
          useRuntimeStore.getState().showToast('未能确认通知已读状态，请稍后重试', 'warning');
        } finally {
          if (notifBag.activeStreamGeneration === gen) {
            notifBag.inFlightMutations--;
            flushTrailingRefreshIfReady(gen);
          }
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
          set({ resolvingIds: {}, loading: false });
          notifBag.activeStreamUserId = userId;
          notifBag.streamSubscribers = 0;
          void get().refreshNotifications();

          notifBag.activeStreamUnsub = subscribeNotificationStream((evt) => {
            if (notifBag.activeStreamGeneration !== streamGen) return;
            if (evt.type === 'notification.sync') {
              if (notifBag.inFlightMutations > 0) {
                deferRefresh(streamGen);
                return;
              }
              if (typeof evt.unread_count === 'number') {
                countSequence++;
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

      refreshNotifications: runRefreshNotifications,

      refreshUnreadCount: async () => {
        const genAtStart = notifBag.activeStreamGeneration;
        if (notifBag.inFlightMutations > 0) {
          deferRefresh(genAtStart);
          return get().unreadCount;
        }
        const request = ++countSequence;
        const mutSeqAtStart = notifBag.notifMutationSeq;
        try {
          const res = await fetchUnreadNotificationCountApi();
          if (
            notifBag.activeStreamGeneration !== genAtStart ||
            request !== countSequence ||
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
        if (id) await markRead(id);
      },

      markAllRead: () => markRead(),

      resolveRequestInline: async (notificationId, requestId, action, grantScope) => {
        if (!requestId) return;
        const gen = notifBag.activeStreamGeneration;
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
          if (notifBag.activeStreamGeneration !== gen) return;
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
          if (notifBag.activeStreamGeneration !== gen) return;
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
