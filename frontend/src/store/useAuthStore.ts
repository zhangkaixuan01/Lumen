import { create } from 'zustand';
import { useRequestEditModalStore } from '@/components/common/RequestEditPermissionModal';
import { type AuthUser, fetchCurrentUser, TOKEN_STORAGE_KEY } from '@/lib/api';
import { stopActiveVoiceAsrSession } from '@/lib/voiceAsrCoordinator';
import { useNavigationStore } from '@/store/useNavigationStore';
import { useNotificationStore } from '@/store/useNotificationStore';
import { type DeepSeekThinkingEffort, usePreferencesStore } from '@/store/usePreferencesStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import { useTeamStore } from '@/store/useTeamStore';

const USER_STORAGE_KEY = 'lumen_auth_user';

function resetAllUserSessionStores(opts?: { preserveView?: boolean }): void {
  stopActiveVoiceAsrSession();
  useRequestEditModalStore.getState().closeRequestEditModal();
  useNotificationStore.getState().resetNotifications();
  useRuntimeStore.getState().resetRuntimeSession();
  useNavigationStore.getState().resetCanvasSession(opts);
  useTeamStore.getState().resetTeams();
  usePreferencesStore.getState().resetAgentComposerDefaults();
  usePreferencesStore.getState().resetUserSessionPreferences();
}

export type PendingIntent =
  | { type: 'enter_canvas'; canvasId?: string }
  | { type: 'enter_workspace' }
  | { type: 'enter_audit' }
  | { type: 'enter_admin_evals'; hash?: string }
  | { type: 'open_share'; canvasId: string }
  | {
      type: 'submit_prompt';
      prompt: string;
      attachedName?: string | null;
      uploadedFiles?: File[];
      modelId?: string;
      modelLabel?: string;
      thinkingEffort?: DeepSeekThinkingEffort | 'off' | 'fast' | 'expert';
      webSearch?: boolean;
    };

function readInitialToken(): string | null {
  try {
    const raw = localStorage.getItem(TOKEN_STORAGE_KEY);
    return raw && raw.trim() ? raw : null;
  } catch {
    return null;
  }
}

function readInitialUser(): AuthUser | null {
  try {
    const raw = localStorage.getItem(USER_STORAGE_KEY);
    if (!raw) {
      localStorage.removeItem(TOKEN_STORAGE_KEY);
      return null;
    }
    const parsed = JSON.parse(raw) as Partial<AuthUser>;
    if (!parsed.id || !parsed.username || !parsed.nickname) {
      localStorage.removeItem(TOKEN_STORAGE_KEY);
      localStorage.removeItem(USER_STORAGE_KEY);
      return null;
    }
    return parsed as AuthUser;
  } catch {
    localStorage.removeItem(TOKEN_STORAGE_KEY);
    localStorage.removeItem(USER_STORAGE_KEY);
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
  markPasswordChangeRequired: () => void;
  logout: () => void;
  hydrateSession: () => Promise<void>;
}

let inflightHydratePromise: Promise<void> | null = null;
let inflightHydrateToken: string | null = null;

const rawToken = readInitialToken();
const initialUser = rawToken ? readInitialUser() : null;
if (!rawToken) {
  try {
    localStorage.removeItem(USER_STORAGE_KEY);
  } catch {
    // ignore storage errors
  }
}

export const useAuthStore = create<AuthStoreState>()((set, get) => ({
  token: initialUser ? rawToken : null,
  user: initialUser,
  authMode:
    typeof window !== 'undefined' && window.location.hash === '#register' ? 'register' : 'login',
  pendingIntent: null,
  completingPostAuth: false,

  setAuthMode: (mode) => set({ authMode: mode }),

  setPendingIntent: (intent) => set({ pendingIntent: intent }),

  consumePendingIntent: () => {
    const current = get().pendingIntent;
    set({ pendingIntent: null });
    return current;
  },

  setCompletingPostAuth: (v) => set({ completingPostAuth: v }),

  setSession: (token, user) => {
    const prevUser = get().user;
    const isAccountSwitch = Boolean(prevUser && prevUser.id !== user.id);
    if (isAccountSwitch) {
      resetAllUserSessionStores({ preserveView: true });
    }
    localStorage.setItem(TOKEN_STORAGE_KEY, token);
    localStorage.setItem(USER_STORAGE_KEY, JSON.stringify(user));
    if (user?.preferences?.media_tier) {
      usePreferencesStore.getState().hydrateUserMediaTier(user.preferences.media_tier);
    }
    set(isAccountSwitch ? { token, user, pendingIntent: null } : { token, user });
  },

  markPasswordChangeRequired: () => {
    const current = get().user;
    if (!current || current.must_change_password) return;
    const updated: AuthUser = { ...current, must_change_password: true };
    try {
      localStorage.setItem(USER_STORAGE_KEY, JSON.stringify(updated));
    } catch {
      // ignore storage errors
    }
    set({ user: updated });
  },

  logout: () => {
    localStorage.removeItem(TOKEN_STORAGE_KEY);
    localStorage.removeItem(USER_STORAGE_KEY);
    resetAllUserSessionStores();
    set({ token: null, user: null, pendingIntent: null, completingPostAuth: false });
  },

  hydrateSession: async () => {
    const token = get().token;
    if (!token) return;
    if (inflightHydratePromise && inflightHydrateToken === token) {
      return inflightHydratePromise;
    }

    const run = (async () => {
      try {
        const freshUser = await fetchCurrentUser();
        let storedToken: string | null = null;
        try {
          storedToken = localStorage.getItem(TOKEN_STORAGE_KEY);
        } catch {
          storedToken = null;
        }
        if (get().token !== token || storedToken !== token) return;
        const prevUser = get().user;
        const isAccountSwitch = Boolean(prevUser && prevUser.id !== freshUser.id);
        if (isAccountSwitch) {
          resetAllUserSessionStores();
        }
        localStorage.setItem(USER_STORAGE_KEY, JSON.stringify(freshUser));
        if (freshUser?.preferences?.media_tier) {
          usePreferencesStore.getState().hydrateUserMediaTier(freshUser.preferences.media_tier);
        }
        set(isAccountSwitch ? { user: freshUser, pendingIntent: null } : { user: freshUser });
      } catch (err) {
        if (get().token !== token) return;
        const status =
          err && typeof err === 'object' && 'status' in err
            ? (err as { status?: unknown }).status
            : undefined;
        // Preserve cached session on transient 5xx or offline/network errors; only log out on HTTP 401
        if (status !== 401) {
          return;
        }
        localStorage.removeItem(TOKEN_STORAGE_KEY);
        localStorage.removeItem(USER_STORAGE_KEY);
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
      if (inflightHydratePromise === run) {
        inflightHydratePromise = null;
        inflightHydrateToken = null;
      }
    });

    inflightHydratePromise = run;
    inflightHydrateToken = token;
    return run;
  },
}));
