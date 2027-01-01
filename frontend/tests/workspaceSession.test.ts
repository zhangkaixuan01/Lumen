// @vitest-environment jsdom
import { afterEach, expect, it, vi } from 'vitest';
import { authHeaders, parseErrorMessage, TOKEN_STORAGE_KEY } from '@/api/client';
import { updateUserProfileApi, type AuthUser } from '@/api/auth';
import { fetchProviderSettingsApi, updateProviderSettingsApi } from '@/api/settings';
import { useNavigationStore } from '@/store/useNavigationStore';
import { continueAfterAuth } from '@/components/auth/postAuthRedirect';
import { useAuthStore as auth, watchExternalSession } from '@/store/useAuthStore';
import { clearTabDrafts, draftKey, readDraft, saveDraft } from '@/store/tabDrafts';
import { useRuntimeStore } from '@/store/useRuntimeStore';

const user = { id: 'a' } as AuthUser;
afterEach(() => {
  localStorage.clear();
  auth.setState({ user: null, token: null });
  vi.unstubAllGlobals();
});

it.each(['b', null, 'a-rotated'])('blocks old drafts, writes and streams before external session %s is loaded', async (token) => {
  const fetch = vi.fn();
  vi.stubGlobal('fetch', fetch);
  auth.getState().setSession('a', user);
  expect(authHeaders()).toEqual({ Authorization: 'Bearer a' });
  const reload = vi.fn();
  const stop = watchExternalSession(reload);
  try {
    if (token) localStorage.setItem(TOKEN_STORAGE_KEY, token);
    else localStorage.removeItem(TOKEN_STORAGE_KEY);
    await expect(updateUserProfileApi({ nickname: 'draft' })).rejects.toThrow('登录状态已变更');
    expect(fetch).not.toHaveBeenCalled();
    auth.getState().setSession('a', user);
    auth.getState().logout();
    expect(localStorage.getItem(TOKEN_STORAGE_KEY)).toBe(token);
    window.dispatchEvent(new StorageEvent('storage', { key: TOKEN_STORAGE_KEY }));
    window.dispatchEvent(new Event('focus'));
    expect(reload).toHaveBeenCalledOnce();
  } finally {
    stop();
  }
});

it('ignores a mismatched response even when the token still matches', () => {
  auth.getState().setSession('a', user);
  auth.getState().setSession('a', { id: 'b' } as AuthUser);
  expect(auth.getState().user?.id).toBe('a');
  expect(JSON.parse(localStorage.getItem('lumen_auth_user')!)).toEqual(user);
});

it('does not erase another tab on a late /me authentication error', async () => {
  const reply = Promise.withResolvers<Response>();
  vi.stubGlobal('fetch', vi.fn().mockReturnValue(reply.promise));
  auth.getState().setSession('a', user);
  const hydrate = auth.getState().hydrateSession();
  localStorage.setItem(TOKEN_STORAGE_KEY, 'b');
  reply.resolve(new Response('{}', { status: 401 }));
  await hydrate;
  expect(localStorage.getItem(TOKEN_STORAGE_KEY)).toBe('b');
});

it('treats an empty legacy storage token as logged out without reloading in a loop', () => {
  localStorage.setItem(TOKEN_STORAGE_KEY, ' ');
  const reload = vi.fn();
  const stop = watchExternalSession(reload);
  expect(reload).not.toHaveBeenCalled();
  expect(authHeaders()).toEqual({});
  stop();
});

it.each([true, false])('checks a late password gate against the active token (required=%s)', async required => {
  auth.getState().setSession('before-change', { ...user, must_change_password: true });
  auth.getState().setSession('after-change', { ...user, must_change_password: false });
  const reply = Promise.withResolvers<Response>();
  const fetch = vi.fn().mockReturnValue(reply.promise);
  vi.stubGlobal('fetch', fetch);
  const stop = watchExternalSession(vi.fn());
  try {
    const delayed = Response.json({}, { status: 403, headers: { 'X-Lumen-Error-Code': 'PASSWORD_CHANGE_REQUIRED' } });
    await parseErrorMessage(delayed, 'blocked');
    expect(auth.getState().user?.must_change_password).toBe(false);
    expect(fetch).toHaveBeenCalledExactlyOnceWith('/api/v1/auth/me', {
      headers: { Authorization: 'Bearer after-change' },
    });
    const pending = auth.getState().hydrateSession();
    reply.resolve(Response.json({ ...user, must_change_password: required }));
    await pending;
    expect(auth.getState().user?.must_change_password).toBe(required);
    expect(JSON.parse(localStorage.getItem('lumen_auth_user')!).must_change_password).toBe(required);
    expect(fetch).toHaveBeenCalledOnce();
  } finally {
    stop();
  }
});

it('keeps the confirmed provider status if the startup read arrives after a settings save', async () => {
  auth.getState().setSession('first', user);
  const startup = Promise.withResolvers<Response>();
  vi.stubGlobal('fetch', vi.fn().mockReturnValueOnce(startup.promise)
    .mockResolvedValueOnce(Response.json({ ark_enabled: true })));
  const read = fetchProviderSettingsApi();
  await updateProviderSettingsApi({ volcengine_ark_api_key: 'fake' });
  startup.resolve(Response.json({ ark_enabled: false }));
  await expect(read).resolves.toEqual({ ark_enabled: true });
});

it('does not use an earlier session’s provider save or queued post-login prompt after token rotation', async () => {
  auth.getState().setSession('first', user);
  auth.getState().setPendingIntent({ type: 'submit_prompt', prompt: 'previous' });
  const read = Promise.withResolvers<Response>();
  const write = Promise.withResolvers<Response>();
  vi.stubGlobal('fetch', vi.fn().mockReturnValueOnce(read.promise).mockReturnValueOnce(write.promise));
  const previousStatus = useRuntimeStore.getState().providerStatus;
  const continuation = continueAfterAuth();
  const save = updateProviderSettingsApi({ volcengine_ark_api_key: 'fake' });
  auth.getState().setSession('rotated', user);
  read.resolve(Response.json({ ark_enabled: false, deepseek_enabled: false }));
  write.resolve(Response.json({ ark_enabled: true }));
  await expect(save).rejects.toThrow('登录状态已变更');
  await continuation;
  expect(useRuntimeStore.getState().providerStatus).toBe(previousStatus);
  expect(useRuntimeStore.getState().pendingByokAction).toBeNull();
  expect(useRuntimeStore.getState().settingsModalOpen).toBe(false);
  expect(fetch).toHaveBeenCalledTimes(2);
});

it.each(['logout', 'switch', 'rotate'])('isolates session drafts on external %s', (action) => {
  auth.getState().setSession('a', user);
  const key = draftKey('home');
  saveDraft(key, { prompt: '未发送' });
  const reload = vi.fn();
  const stop = watchExternalSession(reload);
  try {
    if (action === 'logout') localStorage.removeItem(TOKEN_STORAGE_KEY);
    else {
      localStorage.setItem(TOKEN_STORAGE_KEY, 'new-token');
      if (action === 'switch') localStorage.setItem('lumen_auth_user', JSON.stringify({ id: 'b' }));
    }
    window.dispatchEvent(new Event('focus'));
    expect(reload).toHaveBeenCalledOnce();
    expect(readDraft(key)).toEqual(action === 'rotate' ? { prompt: '未发送' } : null);
  } finally {
    stop();
    clearTabDrafts();
  }
});

it('a failed internal link after login does not silently create an empty canvas', async () => {
  auth.getState().setSession('a', user);
  const nav = useNavigationStore.getState();
  const create = vi.fn();
  const open = vi.fn().mockRejectedValue(new Error('offline'));
  useNavigationStore.setState({ openCanvasInWorkspace: open, createAndOpenCanvas: create });
  try {
    auth.getState().setPendingIntent({ type: 'enter_canvas', canvasId: 'station?node=platform' });
    await continueAfterAuth();
    expect(open).toHaveBeenCalledWith('station?node=platform');
    expect(create).not.toHaveBeenCalled();
  } finally {
    useNavigationStore.setState(nav);
  }
});

it('preserves a guest prompt if the provider lookup fails after login', async () => {
  auth.getState().setSession('a', user);
  const fetch = vi.fn().mockRejectedValue(new Error('offline'));
  vi.stubGlobal('fetch', fetch);
  auth.getState().setPendingIntent({ type: 'submit_prompt', prompt: 'Keep this draft' });
  try {
    await continueAfterAuth();
    expect(fetch).toHaveBeenCalledOnce();
    expect(useRuntimeStore.getState().pendingByokAction).toBeTypeOf('function');
    expect(readDraft(draftKey('home'))).toMatchObject({ prompt: 'Keep this draft' });
  } finally {
    useRuntimeStore.getState().setPendingByokAction(null);
    useRuntimeStore.getState().openSettingsModal(false);
    clearTabDrafts();
  }
});

it('expires an in-memory guest submission at its original deadline, including during first login', async () => {
  const { saveGuestDraft, guestHomeKey } = await import('@/store/tabDrafts');
  const guest = { prompt: 'expired', fileNames: [], importOnly: false };
  saveGuestDraft(guest, true);
  auth.getState().setPendingIntent({ ...guest, type: 'submit_prompt' });
  const future = vi.spyOn(Date, 'now').mockReturnValue(Date.now() + 12 * 3600_000);
  try {
    auth.getState().setSession('initial', { ...user, must_change_password: true });
    expect(auth.getState().consumePendingIntent()).toBeNull();
    expect(sessionStorage.getItem(guestHomeKey)).toBeNull();
    expect(readDraft(draftKey('home'))).toBeNull();
  } finally {
    future.mockRestore();
    clearTabDrafts();
  }
});
