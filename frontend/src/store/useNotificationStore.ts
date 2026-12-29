import { listenForNotifications } from './notificationStream';
import { create, type StoreApi, type UseBoundStore } from 'zustand';
import {
  fetchNotificationsApi,
  fetchUnreadNotificationCountApi,
  markAllNotificationsReadApi,
  markNotificationReadApi,
  resolveEditRequestApi,
  type NotificationCursor,
  type ResolveEditRequestResponse,
} from '@/lib/api';
import { getOrCreateDevSingleton } from '@/store/devSingleton';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import type { NotificationItem } from '@/types/canvas';

interface NotificationStoreState {
  items: NotificationItem[];
  unreadCount: number;
  loading: boolean;
  bellOpen: boolean;
  unreadOnly: boolean;
  listError: 'refresh' | 'more' | null;
  nextCursor: NotificationCursor | null;
  setUnreadOnly: (value: boolean) => Promise<NotificationItem[]>;
  loadMore: () => Promise<NotificationItem[]>;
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
    expectedFolderId?: string,
  ) => Promise<ResolveEditRequestResponse | undefined>;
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

      const runRefreshNotifications = async (more = false): Promise<NotificationItem[]> => {
        const { nextCursor, loading, unreadOnly } = get();
        if (more && (!nextCursor || loading)) return get().items;
        const generation = notifBag.activeStreamGeneration;
        if (notifBag.inFlightMutations > 0) {
          deferRefresh(generation);
          return get().items;
        }
        const mutation = notifBag.notifMutationSeq;
        const request = ++listSequence;
        const countRequest = ++countSequence;
        const current = () => generation === notifBag.activeStreamGeneration && request === listSequence;
        set({ loading: true });
        try {
          const depth = more || !get().bellOpen ? 40 : Math.max(40, get().items.length);
          const list = await fetchNotificationsApi(Math.min(200, depth), {
            cursor: more ? nextCursor : null, unreadOnly,
          });
          if (!current()) return get().items;
          // A read receipt should not collapse an open inbox back to its first 200 rows.
          while (list.next_cursor && list.items.length < depth && depth > 200) {
            if (mutation !== notifBag.notifMutationSeq) break;
            const page = await fetchNotificationsApi(Math.min(200, depth - list.items.length), {
              cursor: list.next_cursor, unreadOnly,
            });
            if (!current()) return get().items;
            list.next_cursor = page.next_cursor;
            if (!page.items.length) break;
            list.items = [...list.items, ...page.items];
          }
          // Current servers include the total, even for a truncated first page.
          const rows = more ? [...get().items, ...list.items] : list.items;
          const items = [...new Map(rows.map((n) => [n.id, n])).values()];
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
          set({
            items, nextCursor: list.next_cursor ?? null, listError: null,
            ...(countRequest === countSequence ? { unreadCount: Math.max(0, count) } : {}),
          });
          return items;
        } catch {
          if (current()) set({ listError: more ? 'more' : 'refresh' });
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
                ? item : { ...item, is_read: true }).filter((item) => !state.unreadOnly || !item.is_read),
              ...(!id && state.unreadOnly && { nextCursor: null }),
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
      unreadOnly: false,
      nextCursor: null,
      listError: null,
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

          notifBag.activeStreamUnsub = listenForNotifications({
            userId,
            current: () => notifBag.activeStreamGeneration === streamGen,
            state: get,
            refreshList: () => get().refreshNotifications(),
            refreshCount: () => get().refreshUnreadCount(),
            setCount: (count) => {
              countSequence++;
              set({ unreadCount: count });
            },
            deferIfMutating: () => {
              if (!notifBag.inFlightMutations) return false;
              deferRefresh(streamGen);
              return true;
            },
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

      refreshNotifications: () => runRefreshNotifications(),
      loadMore: () => runRefreshNotifications(true),
      setUnreadOnly: (value) => {
        listSequence++;
        set({ unreadOnly: value, nextCursor: null, items: [], listError: null });
        return runRefreshNotifications();
      },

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

      resolveRequestInline: async (notificationId, requestId, action, grantScope, expectedFolderId) => {
        if (!requestId) return;
        const gen = notifBag.activeStreamGeneration;
        const key = notificationId || requestId;
        if (get().resolvingIds[key]) return;

        set((s) => ({
          resolvingIds: { ...s.resolvingIds, [key]: true },
        }));

        notifBag.notifMutationSeq++;
        notifBag.inFlightMutations++;
        try {
          const res = await resolveEditRequestApi(requestId, {
            action,
            ...(grantScope ? { grant_scope: grantScope } : {}),
            ...(expectedFolderId ? { expected_folder_id: expectedFolderId } : {}),
          });
          const nextStatus = res.status;
          const effectiveScope = nextStatus === 'approved' ? res.grant_scope ?? null : null;
          if (notifBag.activeStreamGeneration !== gen) return;
          let decremented = 0;
          set((s) => {
            const nextItems = s.items.map((item) => {
              const matchesId = item.id === notificationId;
              const matchesReq = String(item.payload?.request_id ?? '') === requestId;
              if (!matchesId && !matchesReq) return item;
              if (!item.is_read) {
                decremented += 1;
              }
              return {
                ...item,
                is_read: true,
                payload: {
                  ...item.payload,
                  request_status: nextStatus,
                  grant_scope: effectiveScope,
                  resolved_scope: effectiveScope,
                },
              };
            });
            const nextResolving = { ...s.resolvingIds };
            delete nextResolving[key];
            return {
              items: s.unreadOnly ? nextItems.filter((item) => !item.is_read) : nextItems,
              unreadCount: Math.max(0, s.unreadCount - decremented),
              resolvingIds: nextResolving,
            };
          });

          // The resolution transaction already marks every matching notification read.
          if (typeof window !== 'undefined') {
            window.dispatchEvent(
              new CustomEvent('lumen:permissions-updated', {
                detail: {
                  request_id: requestId, action: nextStatus === 'approved' ? 'approve' : 'reject',
                  grant_scope: effectiveScope,
                },
              }),
            );
          }
          return res;
        } catch (err) {
          if (notifBag.activeStreamGeneration !== gen) return;
          set((s) => {
            const nextResolving = { ...s.resolvingIds };
            delete nextResolving[key];
            return { resolvingIds: nextResolving };
          });
          throw err;
        } finally {
          if (notifBag.activeStreamGeneration === gen) {
            notifBag.inFlightMutations--;
            flushTrailingRefreshIfReady(gen);
          }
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
          unreadOnly: false,
          nextCursor: null,
          listError: null,
          resolvingIds: {},
        });
      },
      };
    }),
  );
