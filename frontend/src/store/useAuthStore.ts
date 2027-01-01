import { clearHomeDraft, clearTabDrafts, draftKey, guestHomeKey, guestIntentDeadline, readGuestDraft, saveDraft } from './tabDrafts';
import { create } from 'zustand';
import { invalidateStyleMentionCache } from '@/store/styleMentionCache';
import { type AuthUser, fetchCurrentUser, storedSessionToken, TOKEN_STORAGE_KEY } from '@/lib/api';
import { clearVideoPosterLruCache } from '@/lib/mediaTools';
import {
  safeStorageGet,
  safeStorageRemove,
  safeStorageSet,
} from '@/lib/safeStorage';
import { stopActiveVoiceAsrSession } from '@/lib/voiceAsrCoordinator';
import { getOrCreateDevSingleton } from '@/store/devSingleton';
import { useAudioPlaybackStore } from '@/store/useAudioPlaybackStore';
import { useMcpConnectorsStore } from '@/store/useMcpConnectorsStore';
import { useNavigationStore } from '@/store/useNavigationStore';
import { useNotificationStore } from '@/store/useNotificationStore';
import {
  type DeepSeekThinkingEffort,
  type GenerationModeSpec,
  usePreferencesStore,
} from '@/store/usePreferencesStore';
import { useRequestEditModalStore } from '@/store/useRequestEditModalStore';
import { registerAuthAccessor } from './authAccess';
import { resetUserMemorySync } from './userMemorySync';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import { useTeamStore } from '@/store/useTeamStore';
import type { SelectedStyleRef } from '@/types/canvas';

const USER_STORAGE_KEY = 'lumen_auth_user';

function resetAllUserSessionStores(opts?: { preserveView?: boolean }): void {
  stopActiveVoiceAsrSession();
  useAudioPlaybackStore.getState().stop();
  clearVideoPosterLruCache();
  invalidateStyleMentionCache();
  useRequestEditModalStore.getState().closeRequestEditModal();
  useNotificationStore.getState().resetNotifications();
  useRuntimeStore.getState().resetRuntimeSession();
  useNavigationStore.getState().resetCanvasSession(opts);
  useTeamStore.getState().resetTeams();
  useMcpConnectorsStore.getState().reset();
  usePreferencesStore.getState().resetAgentComposerDefaults();
  usePreferencesStore.getState().resetUserSessionPreferences();
  resetUserMemorySync();
  clearTabDrafts();
}

export type PendingIntent =
  | { type: 'enter_canvas'; canvasId?: string }
  | { type: 'enter_workspace' }
  | { type: 'enter_audit' }
  | { type: 'enter_admin_evals'; hash?: string }
  | { type: 'open_share'; canvasId: string }
  | {
      type: 'submit_prompt';
      importOnly?: boolean;
      prompt: string;
      attachedName?: string | null;
      uploadedFiles?: File[];
      // Recovery never grants permission to resume a request automatically.
      restored?: boolean;
      expiresAt?: number;
      fileNames?: string[];
      modelId?: string;
      modelLabel?: string;
      thinkingEffort?: DeepSeekThinkingEffort | 'off' | 'fast' | 'expert';
      webSearch?: boolean;
      generationMode?: GenerationModeSpec;
      styleRefs?: SelectedStyleRef[];
    };

function recoverGuestIntent(): PendingIntent | null {
  if (typeof window === 'undefined' || !['#login', '#register'].includes(window.location.hash)) return null;
  const draft = readGuestDraft(true);
  return draft ? { type: 'submit_prompt', ...draft, restored: true, expiresAt: guestIntentDeadline() } : null;
}

function readInitialUser(): AuthUser | null {
  try {
    const raw = safeStorageGet(USER_STORAGE_KEY);
    if (!raw) {
      safeStorageRemove(TOKEN_STORAGE_KEY);
      return null;
    }
    const parsed = JSON.parse(raw) as Partial<AuthUser>;
    if (!parsed.id || !parsed.username || !parsed.nickname) {
      safeStorageRemove(TOKEN_STORAGE_KEY);
      safeStorageRemove(USER_STORAGE_KEY);
      return null;
    }
    return parsed as AuthUser;
  } catch {
    safeStorageRemove(TOKEN_STORAGE_KEY);
    safeStorageRemove(USER_STORAGE_KEY);
    return null;
  }
}

interface AuthStoreState {
  token: string | null;
  user: AuthUser | null;
  authMode: 'login' | 'register';
  pendingIntent: PendingIntent | null;
  completingPostAuth: boolean;

  setAuthMode: (mode: 'login' | 'register') => void;
  setPendingIntent: (intent: PendingIntent | null) => void;
  consumePendingIntent: () => PendingIntent | null;
  setCompletingPostAuth: (v: boolean) => void;
  setSession: (token: string, user: AuthUser) => void;
  logout: () => void;
  hydrateSession: () => Promise<void>;
}

const hydrateBag = getOrCreateDevSingleton<{
  inflightHydratePromise: Promise<void> | null;
  inflightHydrateToken: string | null;
}>('useAuthStore:hydrateBag', () => ({
  inflightHydratePromise: null,
  inflightHydrateToken: null,
}));

const rawToken = storedSessionToken();
const initialUser = rawToken ? readInitialUser() : null;
if (!rawToken) {
  safeStorageRemove(USER_STORAGE_KEY);
} else if (initialUser?.preferences) {
  if (
    initialUser.preferences.generation_mode &&
    safeStorageGet('lumen_generation_mode') === null
  ) {
    usePreferencesStore
      .getState()
      .hydrateUserGenerationMode(initialUser.preferences.generation_mode);
  }
  if (
    initialUser.preferences.media_tier &&
    safeStorageGet('lumen_media_quality_tier') === null
  ) {
    usePreferencesStore.getState().hydrateUserMediaTier(initialUser.preferences.media_tier);
  }
}

export const useAuthStore = getOrCreateDevSingleton('useAuthStore', () =>
  create<AuthStoreState>()((set, get) => ({
  token: initialUser ? rawToken : null,
  user: initialUser,
  authMode:
    typeof window !== 'undefined' && window.location.hash === '#register' ? 'register' : 'login',
  pendingIntent: initialUser ? null : recoverGuestIntent(),
  completingPostAuth: false,

  setAuthMode: (mode) => set({ authMode: mode }),

  setPendingIntent: (intent) => set({
    pendingIntent: intent?.type === 'submit_prompt' && !get().user
      ? { ...intent, expiresAt: intent.expiresAt ?? guestIntentDeadline() } : intent,
  }),

  consumePendingIntent: () => {
    const current = get().pendingIntent;
    set({ pendingIntent: null });
    if (current?.type === 'submit_prompt' && current.expiresAt != null && current.expiresAt <= Date.now()) {
      clearHomeDraft(guestHomeKey);
      return null;
    }
    return current;
  },

  setCompletingPostAuth: (v) => set({ completingPostAuth: v }),

  setSession: (token, user) => {
    const { token: prevToken, user: prevUser } = get();
    if (storedSessionToken() !== prevToken) return;
    if (prevUser && prevToken === token && prevUser.id !== user.id) return;
    const isAccountSwitch = Boolean(prevUser && prevUser.id !== user.id);
    if (isAccountSwitch) {
      resetAllUserSessionStores({ preserveView: true });
    } else if (!prevUser || get().token !== token) {
      invalidateStyleMentionCache();
    }
    safeStorageSet(TOKEN_STORAGE_KEY, token);
    safeStorageSet(USER_STORAGE_KEY, JSON.stringify(user));
    if (user?.preferences?.media_tier) {
      usePreferencesStore.getState().hydrateUserMediaTier(user.preferences.media_tier);
    }
    if (user?.preferences?.generation_mode) {
      usePreferencesStore.getState().hydrateUserGenerationMode(user.preferences.generation_mode);
    }
    set(isAccountSwitch ? { token, user, pendingIntent: null } : { token, user });
    if (!prevUser) {
      // Claim the backup for this account before a mandatory password change can interrupt login.
      const guest = readGuestDraft(true);
      const pending = get().pendingIntent;
      if (pending?.type === 'submit_prompt') {
        if ((pending.expiresAt != null && pending.expiresAt <= Date.now()) || (pending.restored && !guest)) {
          set({ pendingIntent: null });
        } else if (guest) {
          saveDraft(draftKey('home'), guest);
        }
      }
      clearHomeDraft(guestHomeKey);
    }
  },

  logout: () => {
    if (storedSessionToken() !== get().token) return;
    safeStorageRemove(TOKEN_STORAGE_KEY);
    safeStorageRemove(USER_STORAGE_KEY);
    resetAllUserSessionStores();
    set({ token: null, user: null, pendingIntent: null, completingPostAuth: false });
  },

  hydrateSession: async () => {
    const token = get().token;
    if (!token) return;
    if (hydrateBag.inflightHydratePromise && hydrateBag.inflightHydrateToken === token) {
      return hydrateBag.inflightHydratePromise;
    }

    const run = (async () => {
      try {
        const freshUser = await fetchCurrentUser();
        const storedToken = storedSessionToken();
        if (get().token !== token || storedToken !== token) return;
        const prevUser = get().user;
        const isAccountSwitch = Boolean(prevUser && prevUser.id !== freshUser.id);
        if (isAccountSwitch) {
          resetAllUserSessionStores();
        } else if (!prevUser) {
          invalidateStyleMentionCache();
        }
        safeStorageSet(USER_STORAGE_KEY, JSON.stringify(freshUser));
        if (freshUser?.preferences?.media_tier) {
          usePreferencesStore.getState().hydrateUserMediaTier(freshUser.preferences.media_tier);
        }
        if (freshUser?.preferences?.generation_mode) {
          usePreferencesStore
            .getState()
            .hydrateUserGenerationMode(freshUser.preferences.generation_mode);
        }
        set(isAccountSwitch ? { user: freshUser, pendingIntent: null } : { user: freshUser });
      } catch (err) {
        if (get().token !== token || storedSessionToken() !== token) return;
        const status =
          err && typeof err === 'object' && 'status' in err
            ? (err as { status?: unknown }).status
            : undefined;
        // Preserve cached session on transient 5xx or offline/network errors; only log out on HTTP 401
        if (status !== 401) {
          return;
        }
        safeStorageRemove(TOKEN_STORAGE_KEY);
        safeStorageRemove(USER_STORAGE_KEY);
        resetAllUserSessionStores();

        const hash = typeof window !== 'undefined' ? window.location.hash : '';
        if (hash.startsWith('#share/')) {
          const sid = hash.slice('#share/'.length).split('?')[0];
          set({ token: null, user: null, pendingIntent: null, completingPostAuth: false });
          if (sid) {
            useNavigationStore.getState().enterSharedCanvas(sid);
          } else {
            useNavigationStore.getState().goHome();
          }
        } else if (hash.startsWith('#canvas')) {
          const rawTarget = hash.startsWith('#canvas/') ? hash.slice('#canvas/'.length) : '';
          set({
            token: null,
            user: null,
            completingPostAuth: false,
            authMode: 'login',
            pendingIntent: {
              type: 'enter_canvas',
              ...(rawTarget ? { canvasId: rawTarget } : {}),
            },
          });
          useNavigationStore.getState().enterAuth('login');
        } else if (hash === '#workspace') {
          set({
            token: null,
            user: null,
            completingPostAuth: false,
            authMode: 'login',
            pendingIntent: { type: 'enter_workspace' },
          });
          useNavigationStore.getState().enterAuth('login');
        } else if (
          hash === '#/audit' ||
          hash.startsWith('#/audit?') ||
          hash === '#audit' ||
          hash.startsWith('#audit?')
        ) {
          set({
            token: null,
            user: null,
            completingPostAuth: false,
            authMode: 'login',
            pendingIntent: { type: 'enter_audit' },
          });
          useNavigationStore.getState().enterAuth('login');
        } else if (
          hash === '#/admin/evals' ||
          hash.startsWith('#/admin/evals?') ||
          hash === '#admin/evals' ||
          hash.startsWith('#admin/evals?')
        ) {
          set({
            token: null,
            user: null,
            completingPostAuth: false,
            authMode: 'login',
            pendingIntent: { type: 'enter_admin_evals', hash },
          });
          useNavigationStore.getState().enterAuth('login');
        } else if (hash === '#login' || hash === '#register') {
          const mode = hash === '#register' ? 'register' : 'login';
          set({
            token: null,
            user: null,
            completingPostAuth: false,
            authMode: mode,
            pendingIntent: get().pendingIntent,
          });
          useNavigationStore.getState().enterAuth(mode);
        } else {
          set({ token: null, user: null, pendingIntent: null, completingPostAuth: false });
          useNavigationStore.getState().goHome();
        }
      }
    })().finally(() => {
      if (hydrateBag.inflightHydratePromise === run) {
        hydrateBag.inflightHydratePromise = null;
        hydrateBag.inflightHydrateToken = null;
      }
    });

    hydrateBag.inflightHydratePromise = run;
    hydrateBag.inflightHydrateToken = token;
    return run;
  },
})),
);

registerAuthAccessor(() => useAuthStore.getState());

// Rebuild the tab from the new session. Calling logout() here would erase
// the other tab's freshly stored identity and preferences.
export function watchExternalSession(reload = () => window.location.reload()) {
  let reloading = false;
  const check = () => {
    const token = storedSessionToken();
    if (reloading || token === useAuthStore.getState().token) return;
    reloading = true;
    // sessionStorage survives reloads, including a logout or account switch in a different tab.
    let nextUserId: unknown;
    try { nextUserId = JSON.parse(safeStorageGet(USER_STORAGE_KEY) ?? 'null')?.id; } catch { /* no identity */ }
    if (!token || !nextUserId || nextUserId !== useAuthStore.getState().user?.id) clearTabDrafts();
    reload();
  };
  const onStorage = (event: StorageEvent) => {
    if (event.key === TOKEN_STORAGE_KEY || event.key === null) check();
  };
  // HTTP 401 / 403 and socket 4401 / 4403 can arrive after a password
  // rotation or sign-in. Only the current session's /me can set its gate.
  const revalidate = () => {
    check();
    if (!reloading) void useAuthStore.getState().hydrateSession();
  };
  window.addEventListener('storage', onStorage);
  window.addEventListener('lumen:password-change-required', revalidate);
  window.addEventListener('lumen:auth-unauthorized', revalidate);
  window.addEventListener('pageshow', check);
  window.addEventListener('focus', check);
  check();
  return () => {
    window.removeEventListener('storage', onStorage);
    window.removeEventListener('lumen:password-change-required', revalidate);
    window.removeEventListener('lumen:auth-unauthorized', revalidate);
    window.removeEventListener('pageshow', check);
    window.removeEventListener('focus', check);
  };
}
