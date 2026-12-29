import { shareNotifications } from './sharedNotifications';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import { useTeamStore } from '@/store/useTeamStore';

const membershipReasons = new Set(['team_invited', 'team_member_removed', 'team_deleted']);
const permissionReasons = new Set([
  'edit_request_approved', 'edit_request_rejected', 'edit_permission_revoked',
]);

/** Keep frame counts authoritative, batching expensive reads across bursts. */
export function listenForNotifications(opts: {
  userId: string;
  current: () => boolean;
  state: () => { unreadCount: number; bellOpen: boolean };
  setCount: (count: number) => void;
  refreshList: () => Promise<unknown>;
  refreshCount: () => Promise<number>;
  deferIfMutating: () => boolean;
}) {
  let timer: ReturnType<typeof setTimeout> | undefined;
  let connected = false;
  let needsList = false;
  let needsCount = false;
  let permissionsChanged = false;
  let membershipChanged = false;
  let notify = false;
  const flush = () => {
    timer = undefined;
    if (!opts.current()) return;
    if (membershipChanged) void useTeamStore.getState().loadTeams().catch(() => {});
    if (permissionsChanged && typeof window !== 'undefined') {
      window.dispatchEvent(new CustomEvent('lumen:permissions-updated', {
        detail: { fromNotificationStream: true },
      }));
    }
    if (notify) useRuntimeStore.getState().showToast('收到新的协作通知', 'info');
    if (needsList && opts.state().bellOpen) void opts.refreshList();
    else if (needsCount) void opts.refreshCount();
    permissionsChanged = membershipChanged = needsList = needsCount = notify = false;
  };
  const stop = shareNotifications(opts.userId, (evt) => {
    if (!opts.current()) return;
    const sync = evt.type === 'notification.sync';
    const reconnect = sync && connected;
    connected = true;
    const reason = evt.reason || '';
    membershipChanged ||= reconnect || membershipReasons.has(reason);
    permissionsChanged ||= membershipChanged || permissionReasons.has(reason);
    if (!opts.deferIfMutating()) {
      const count = evt.unread_count;
      needsCount = typeof count !== 'number' || !Number.isSafeInteger(count) || count < 0;
      if (!needsCount && typeof count === 'number') {
        notify ||= !sync && count > opts.state().unreadCount;
        opts.setCount(count);
      }
      needsList ||= (!sync || reconnect) && opts.state().bellOpen;
    }
    if (!timer && (permissionsChanged || needsList || needsCount || notify)) {
      timer = setTimeout(flush, 100);
    }
  });
  return () => {
    clearTimeout(timer);
    stop();
  };
}
