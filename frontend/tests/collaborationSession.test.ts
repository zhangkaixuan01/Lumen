// @vitest-environment jsdom
import { afterEach, expect, it, vi } from 'vitest';
import * as api from '@/lib/api';
import { useNotificationStore as inbox } from '@/store/useNotificationStore';
import { useTeamStore as teams } from '@/store/useTeamStore';
import type { NotificationItem, TeamItem } from '@/types/canvas';

function team(id: string): TeamItem {
  return { id, name: id, owner_id: id, created_at: '', updated_at: '', is_default: true };
}

function notice(id: string): NotificationItem {
  return { id, kind: 'edit_request', title: id, body: '', payload: {}, is_read: false, created_at: '' };
}

afterEach(() => {
  teams.getState().resetTeams();
  inbox.getState().resetNotifications();
  vi.restoreAllMocks();
});

it.each([true, false])('older team lists cannot replace newer selections (reset %s)', async (reset) => {
  const first = Promise.withResolvers<TeamItem[]>();
  vi.spyOn(api, 'fetchTeamsApi').mockReturnValueOnce(first.promise).mockResolvedValueOnce([team('current')]);
  const pending = teams.getState().loadTeams();
  if (reset) teams.getState().resetTeams();
  await teams.getState().loadTeams();
  first.resolve([team('old')]);
  expect(await pending).toEqual(reset ? [] : [team('current')]);
  expect(teams.getState().activeTeamId).toBe('current');
  expect(localStorage.getItem('lumen_active_team_id')).toBe('current');
});

it('an overlapping roster refresh cannot make the workspace mistake an empty cache for lost access', async () => {
  const older = Promise.withResolvers<TeamItem[]>();
  const newer = Promise.withResolvers<TeamItem[]>();
  vi.spyOn(api, 'fetchTeamsApi').mockReturnValueOnce(older.promise).mockReturnValueOnce(newer.promise);
  const restore = teams.getState().loadTeams();
  const refresh = teams.getState().loadTeams();
  older.resolve([team('old')]);
  await older.promise;
  newer.resolve([team('current')]);
  expect(await restore).toEqual([team('current')]);
  expect(await refresh).toEqual([team('current')]);
});

it('a creation finishing after logout cannot restore the previous team', async () => {
  const creation = Promise.withResolvers<TeamItem>();
  vi.spyOn(api, 'createTeamApi').mockReturnValueOnce(creation.promise);
  const pending = teams.getState().createTeam('before');
  teams.getState().resetTeams();
  creation.resolve(team('before'));
  await expect(pending).rejects.toThrow('账号已切换');
  expect(teams.getState().teams).toEqual([]);
  expect(localStorage.getItem('lumen_active_team_id')).toBeNull();
});

it('a list read overlapping creation does not duplicate the new team', async () => {
  const creation = Promise.withResolvers<TeamItem>();
  vi.spyOn(api, 'createTeamApi').mockReturnValueOnce(creation.promise);
  vi.spyOn(api, 'fetchTeamsApi').mockResolvedValueOnce([team('one')]);
  const pending = teams.getState().createTeam('one');
  await teams.getState().loadTeams();
  creation.resolve(team('one'));
  await pending;
  expect(teams.getState().teams).toEqual([team('one')]);
});

it.each(['one', 'all'])('failed mark read keeps the offline inbox intact (%s)', async (method) => {
  const items = [notice('first'), notice('next')];
  inbox.setState({ items, unreadCount: 3 });
  vi.spyOn(api, 'markNotificationReadApi').mockRejectedValue(Error('offline'));
  vi.spyOn(api, 'markAllNotificationsReadApi').mockRejectedValue(Error('offline'));
  const refresh = vi.spyOn(api, 'fetchNotificationsApi').mockRejectedValue(Error('offline'));
  if (method === 'one') await inbox.getState().markRead('first');
  else await inbox.getState().markAllRead();
  await vi.waitFor(() => expect(refresh).toHaveBeenCalledOnce());
  expect(inbox.getState().items).toEqual(items);
  expect(inbox.getState().unreadCount).toBe(3);
});

it('a lost acknowledgement reconciles with the server and keeps totals beyond the first page', async () => {
  const n = notice('first');
  inbox.setState({ items: [n], unreadCount: 45 });
  vi.spyOn(api, 'markNotificationReadApi').mockRejectedValue(Error('lost ack'));
  vi.spyOn(api, 'fetchNotificationsApi').mockResolvedValue({ items: [{ ...n, is_read: true }], unread_count: 44 });
  const count = vi.spyOn(api, 'fetchUnreadNotificationCountApi');
  await inbox.getState().markRead('first');
  await vi.waitFor(() => expect(inbox.getState().unreadCount).toBe(44));
  expect(inbox.getState().items[0].is_read).toBe(true);
  expect(count).not.toHaveBeenCalled();
});

it('an older count cannot overwrite a newer one', async () => {
  const first = Promise.withResolvers<{ unread_count: number }>();
  vi.spyOn(api, 'fetchUnreadNotificationCountApi').mockReturnValueOnce(first.promise)
    .mockResolvedValueOnce({ unread_count: 2 });
  const pending = inbox.getState().refreshUnreadCount();
  await inbox.getState().refreshUnreadCount();
  first.resolve({ unread_count: 1 });
  await pending;
  expect(inbox.getState().unreadCount).toBe(2);
});

it('keeps the latest inbox and supports legacy responses without totals', async () => {
  const first = Promise.withResolvers<{ items: NotificationItem[] }>();
  vi.spyOn(api, 'fetchNotificationsApi').mockReturnValueOnce(first.promise)
    .mockResolvedValueOnce({ items: [notice('second')] });
  vi.spyOn(api, 'fetchUnreadNotificationCountApi').mockResolvedValue({ unread_count: 5 });
  const pending = inbox.getState().refreshNotifications();
  await inbox.getState().refreshNotifications();
  first.resolve({ items: [] });
  await pending;
  expect(inbox.getState()).toMatchObject({ items: [notice('second')], unreadCount: 5, loading: false });
});

it('an old approval cannot notify a different session or mark its inbox read', async () => {
  const approval = Promise.withResolvers<{ request_id: string; status: string }>();
  vi.spyOn(api, 'resolveEditRequestApi').mockReturnValueOnce(approval.promise);
  const read = vi.spyOn(api, 'markNotificationReadApi').mockResolvedValue(undefined);
  const pending = inbox.getState().resolveRequestInline('same', 'old', 'approve');
  inbox.getState().resetNotifications();
  inbox.setState({ items: [notice('same')], unreadCount: 1 });
  approval.resolve({ request_id: 'old', status: 'approved' });
  await pending;
  expect(read).not.toHaveBeenCalled();
  expect(inbox.getState().unreadCount).toBe(1);
});

it('overlapping reads of one item only decrement once, then mark all reads the entire inbox', async () => {
  const first = Promise.withResolvers<void>();
  vi.spyOn(api, 'markNotificationReadApi').mockReturnValueOnce(first.promise).mockResolvedValueOnce(undefined);
  vi.spyOn(api, 'markAllNotificationsReadApi').mockResolvedValue(undefined);
  inbox.setState({ items: [notice('a'), notice('b')], unreadCount: 45 });
  const pending = inbox.getState().markRead('a');
  await inbox.getState().markRead('a');
  first.resolve();
  await pending;
  expect(inbox.getState().unreadCount).toBe(44);
  expect(inbox.getState().items.map((n) => n.is_read)).toEqual([true, false]);
  await inbox.getState().markAllRead();
  expect(inbox.getState().unreadCount).toBe(0);
  expect(inbox.getState().items.every((n) => n.is_read)).toBe(true);
});

it('a late mark-all result cannot change the next account', async () => {
  const pending = Promise.withResolvers<void>();
  vi.spyOn(api, 'markAllNotificationsReadApi').mockReturnValueOnce(pending.promise);
  const write = inbox.getState().markAllRead();
  inbox.getState().resetNotifications();
  inbox.setState({ items: [notice('new')], unreadCount: 1 });
  pending.resolve();
  await write;
  expect(inbox.getState()).toMatchObject({ items: [notice('new')], unreadCount: 1 });
});

it('refresh requests during marks are merged and reconciled after commit', async () => {
  const pending = Promise.withResolvers<void>();
  vi.spyOn(api, 'markAllNotificationsReadApi').mockReturnValueOnce(pending.promise);
  const fetch = vi.spyOn(api, 'fetchNotificationsApi').mockResolvedValueOnce({
    items: [notice('after')], unread_count: 1,
  });
  const write = inbox.getState().markAllRead();
  await inbox.getState().refreshNotifications();
  await inbox.getState().refreshUnreadCount();
  expect(fetch).not.toHaveBeenCalled();
  pending.resolve();
  await write;
  await vi.waitFor(() => expect(inbox.getState().unreadCount).toBe(1));
  expect(fetch).toHaveBeenCalledOnce();
});

it('keeps the actual approval and scope on a stale reject and exposes both to listeners', async () => {
  const n = { ...notice('ask'), payload: { resource_type: 'canvas', request_id: 'req' } };
  inbox.setState({ items: [n], unreadCount: 1 });
  vi.spyOn(api, 'resolveEditRequestApi').mockResolvedValue({
    request_id: 'req', status: 'approved', grant_scope: 'folder',
  });
  const listener = vi.fn();
  window.addEventListener('lumen:permissions-updated', listener, { once: true });
  const actual = await inbox.getState().resolveRequestInline(n.id, 'req', 'reject');
  expect(actual?.status).toBe('approved');
  expect(inbox.getState().items[0].payload).toMatchObject({
    request_status: 'approved', grant_scope: 'folder', resolved_scope: 'folder',
  });
  expect(inbox.getState().unreadCount).toBe(0);
  expect(listener.mock.calls[0][0].detail).toMatchObject({ action: 'approve', grant_scope: 'folder' });
});

it('binds an upgrade to the displayed folder and does not infer a grant when already rejected', async () => {
  inbox.setState({ items: [notice('ask')], unreadCount: 1 });
  const post = vi.spyOn(api, 'resolveEditRequestApi').mockResolvedValue({
    request_id: 'req', status: 'rejected', grant_scope: null,
  });
  await inbox.getState().resolveRequestInline('ask', 'req', 'approve', 'folder', 'original');
  expect(post).toHaveBeenCalledWith('req', {
    action: 'approve', grant_scope: 'folder', expected_folder_id: 'original',
  });
  expect(inbox.getState().items[0].payload).toMatchObject({
    request_status: 'rejected', grant_scope: null, resolved_scope: null,
  });
});

it('loads history and retries failed pages without losing the earlier page or double-counting it', async () => {
  const cursor = { before_id: 'n', before_created_at: '2026-10-10T05:00:00Z' };
  const page = vi.spyOn(api, 'fetchNotificationsApi')
    .mockResolvedValueOnce({ items: [notice('a')], next_cursor: cursor, unread_count: 2 })
    .mockRejectedValueOnce(new Error('offline'))
    .mockResolvedValueOnce({ items: [notice('a'), notice('b')], unread_count: 2 });
  await inbox.getState().refreshNotifications();
  await inbox.getState().loadMore();
  expect(inbox.getState()).toMatchObject({ items: [notice('a')], listError: 'more', nextCursor: cursor });
  await inbox.getState().loadMore();
  expect(page).toHaveBeenLastCalledWith(40, { cursor, unreadOnly: false });
  expect(inbox.getState()).toMatchObject({ items: [notice('a'), notice('b')], listError: null, nextCursor: null });
  vi.spyOn(api, 'markNotificationReadApi').mockResolvedValue(undefined);
  await inbox.getState().markRead('b');
  expect(inbox.getState().items[1].is_read).toBe(true);
  expect(inbox.getState().unreadCount).toBe(1);
});

it('discards a late page when switching filters and removes read items from unread-only view', async () => {
  const more = Promise.withResolvers<api.NotificationsListResponse>();
  inbox.setState({ nextCursor: { before_id: 'n', before_created_at: '2026-10-10T05:00:00Z' } });
  vi.spyOn(api, 'fetchNotificationsApi').mockReturnValueOnce(more.promise)
    .mockResolvedValueOnce({ items: [notice('unread')], unread_count: 1 });
  const old = inbox.getState().loadMore();
  await inbox.getState().setUnreadOnly(true);
  more.resolve({ items: [notice('stale')], unread_count: 2 });
  await old;
  expect(inbox.getState().items).toEqual([notice('unread')]);
  vi.spyOn(api, 'markAllNotificationsReadApi').mockResolvedValue(undefined);
  await inbox.getState().markAllRead();
  expect(inbox.getState().items).toEqual([]);
});

it('coalesces team and permission frames, reuses counts and cancels pending refresh on logout', async () => {
  vi.useFakeTimers();
  const list = vi.spyOn(api, 'fetchNotificationsApi').mockResolvedValue({ items: [], unread_count: 0 });
  const count = vi.spyOn(api, 'fetchUnreadNotificationCountApi').mockResolvedValue({ unread_count: 7 });
  const load = vi.spyOn(api, 'fetchTeamsApi').mockResolvedValue([team('remaining')]);
  const stream = vi.spyOn(api, 'subscribeNotificationStream').mockReturnValue(() => {});
  const listener = vi.fn();
  window.addEventListener('lumen:permissions-updated', listener);
  try {
    inbox.getState().startNotificationStream('a');
    // No Web Locks in jsdom. Elect the owner before delivering the first frame.
    vi.advanceTimersByTime(100);
    expect(stream).toHaveBeenCalledOnce();
    const emit = stream.mock.calls[0][0];
    emit({ type: 'notification.sync', unread_count: 0 });
    for (const reason of ['team_member_removed', 'team_deleted', 'edit_permission_revoked']) {
      emit({ type: 'notification.updated', unread_count: 6, reason });
    }
    await vi.advanceTimersByTimeAsync(120);
    expect(inbox.getState().unreadCount).toBe(6);
    expect(count).not.toHaveBeenCalled();
    expect(list).toHaveBeenCalledOnce();
    expect(listener).toHaveBeenCalledOnce();
    expect(load).toHaveBeenCalledOnce();
    expect(teams.getState().activeTeamId).toBe('remaining');
    emit({ type: 'notification.updated' });
    emit({ type: 'notification.updated' });
    await vi.advanceTimersByTimeAsync(120);
    expect(count).toHaveBeenCalledOnce();
    expect(inbox.getState().unreadCount).toBe(7);
    emit({ type: 'notification.updated', reason: 'team_deleted' });
    inbox.getState().resetNotifications();
    await vi.advanceTimersByTimeAsync(120);
    expect(load).toHaveBeenCalledOnce();
    expect(listener).toHaveBeenCalledOnce();
  } finally {
    window.removeEventListener('lumen:permissions-updated', listener);
    vi.useRealTimers();
  }
});

it('preserves open history past 200 notifications when reconciling read receipts', async () => {
  const items = Array.from({ length: 240 }, (_, i) => notice('item' + i));
  inbox.setState({ items, unreadCount: items.length, bellOpen: true });
  const cursor = { before_id: 'item199', before_created_at: '2026-11-01T03:00:00Z' };
  const get = vi.spyOn(api, 'fetchNotificationsApi')
    .mockResolvedValueOnce({ items: items.slice(0, 200), unread_count: 239, next_cursor: cursor })
    .mockResolvedValueOnce({ items: items.slice(200).map((n) => n.id === 'item239' ? { ...n, is_read: true } : n) });
  await inbox.getState().refreshNotifications();
  expect(inbox.getState().items).toHaveLength(240);
  expect(inbox.getState().items[239].is_read).toBe(true);
  expect(get).toHaveBeenLastCalledWith(40, { cursor, unreadOnly: false });
  expect(inbox.getState().unreadCount).toBe(239);
});

it('reconciles authoritative stream frames during a resolution without decrementing twice', async () => {
  const pending = Promise.withResolvers<api.ResolveEditRequestResponse>();
  const subscription = vi.spyOn(api, 'subscribeNotificationStream').mockReturnValue(() => {});
  vi.spyOn(api, 'resolveEditRequestApi').mockReturnValueOnce(pending.promise);
  const n = notice('ask');
  vi.spyOn(api, 'fetchNotificationsApi')
    .mockResolvedValueOnce({ items: [n], unread_count: 4 })
    .mockResolvedValueOnce({ items: [{ ...n, is_read: true }], unread_count: 3 });
  inbox.getState().startNotificationStream('a');
  await vi.waitFor(() => expect(inbox.getState().unreadCount).toBe(4));
  await vi.waitFor(() => expect(subscription).toHaveBeenCalledOnce());
  const approval = inbox.getState().resolveRequestInline('ask', 'req', 'approve');
  subscription.mock.calls[0][0]({ type: 'notification.updated', unread_count: 3, reason: 'request_approved' });
  pending.resolve({ request_id: 'req', status: 'approved', grant_scope: 'canvas' });
  await approval;
  expect(inbox.getState().unreadCount).toBe(3);
  await Promise.resolve();
  expect(inbox.getState().unreadCount).toBe(3);
});
