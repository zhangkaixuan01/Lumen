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
