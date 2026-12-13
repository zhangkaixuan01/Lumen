import {
  DEFAULT_GENERATION_MODE,
  normalizeGenerationMode,
} from '@/config/agentPreferences';
import { updateUserPreferencesApi } from '@/lib/api';
import { useAuthStore } from '@/store/useAuthStore';
import { usePreferencesStore } from '@/store/usePreferencesStore';
import type { GenerationAutonomy } from '@/types/canvas';

let genModePrefSeq = 0;
let genModeSwitchSeq = 0;

function nonEmptyValue(raw: unknown): unknown {
  if (typeof raw === 'string') {
    return raw.trim() ? raw : undefined;
  }
  return raw;
}

/**
 * Resolve the effective generation mode across canvas setting, authenticated user
 * preference, local preferences store, and the fail-closed default ('smart').
 */
export function resolveEffectiveGenerationMode(
  canvasGenMode?: unknown,
  userPrefGenMode?: unknown,
  prefStoreGenMode?: unknown,
): GenerationAutonomy {
  return normalizeGenerationMode(
    nonEmptyValue(canvasGenMode) ??
      nonEmptyValue(userPrefGenMode) ??
      nonEmptyValue(prefStoreGenMode) ??
      DEFAULT_GENERATION_MODE,
  );
}

/**
 * Advance the preference-sync sequence counter so any older in-flight
 * `syncUserGenerationModePreference` response is discarded (e.g. when
 * `SettingsModal` submits a full preferences save).
 */
export function bumpGenerationModePrefSeq(): number {
  return ++genModePrefSeq;
}

/**
 * Immediately update the local preferences store and, if authenticated,
 * persist `generation_mode` to the user account with monotonic sequence
 * protection against out-of-order HTTP responses.
 */
export async function syncUserGenerationModePreference(
  mode: GenerationAutonomy,
): Promise<void> {
  const normalized = normalizeGenerationMode(mode);
  usePreferencesStore.getState().setGenerationMode(normalized);
  const curToken = useAuthStore.getState().token;
  if (!curToken) return;
  const mySeq = ++genModePrefSeq;
  try {
    const updatedUser = await updateUserPreferencesApi({ generation_mode: normalized });
    if (mySeq === genModePrefSeq && useAuthStore.getState().token === curToken) {
      useAuthStore.getState().setSession(curToken, updatedUser);
    }
  } catch {
    // Ignore preference sync failure; local preference (and canvas setting if any) already updated
  }
}

/**
 * Unified generation-mode switcher used across Home, Canvas toolbar,
 * GenerationModeChip, and Drawer compact settings.
 *
 * NOTE: Accepts an optional `syncCanvasFn` callback instead of statically
 * importing `useCanvasStore`, keeping `HomeLanding` code-split cleanly.
 */
export async function switchGenerationMode(
  mode: GenerationAutonomy,
  opts?: {
    syncCanvasFn?: (patch: { generation_mode: GenerationAutonomy }) => Promise<boolean>;
    prevMode?: GenerationAutonomy;
    getFallbackMode?: () => GenerationAutonomy;
  },
): Promise<boolean> {
  const normalized = normalizeGenerationMode(mode);
  const mySwitchSeq = ++genModeSwitchSeq;
  usePreferencesStore.getState().setGenerationMode(normalized);

  if (opts?.syncCanvasFn) {
    const ok = await opts.syncCanvasFn({ generation_mode: normalized });
    if (!ok) {
      if (mySwitchSeq === genModeSwitchSeq) {
        const rawFallback = opts.getFallbackMode ? opts.getFallbackMode() : opts.prevMode;
        if (rawFallback) {
          const rolledBack = normalizeGenerationMode(rawFallback);
          usePreferencesStore.getState().setGenerationMode(rolledBack);
          const authState = useAuthStore.getState();
          if (
            authState.token &&
            authState.user?.preferences?.generation_mode !== rolledBack
          ) {
            void syncUserGenerationModePreference(rolledBack);
          }
        }
      }
      return false;
    }
    if (mySwitchSeq !== genModeSwitchSeq) {
      return true;
    }
  }

  await syncUserGenerationModePreference(normalized);
  return true;
}
