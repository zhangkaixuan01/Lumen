import { create, type StoreApi, type UseBoundStore } from 'zustand';
import { registerAgentRunDefaultsProvider } from '@/api/agentRuns';
import {
  AGENT_MODEL_OPTIONS,
  AGENT_THINKING_OPTIONS,
  type AgentModelSpec,
  type BasicAgentProviderStatus,
  DEFAULT_AGENT_MODEL,
  DEFAULT_AGENT_THINKING,
  DEFAULT_AGENT_WEB_SEARCH,
  DEFAULT_GENERATION_MODE,
  DEFAULT_MEDIA_QUALITY_TIER,
  type DeepSeekThinkingEffort,
  GENERATION_MODE_OPTIONS,
  type GenerationModeSpec,
  getRegisteredAgentProviderStatus,
  isVolcengineAgentModel,
  MEDIA_QUALITY_TIER_OPTIONS,
  type MediaQualityTier,
  normalizeGenerationMode,
  normalizeMediaQualityTier,
  registerAgentProviderStatusGetter,
  resolvePreferredDefaultAgentModel,
} from '@/config/agentPreferences';
import {
  safeStorageGet,
  safeStorageRemove,
  safeStorageSet,
} from '@/lib/safeStorage';
import { getOrCreateDevSingleton, runDevSingletonOnce } from '@/store/devSingleton';

export {
  AGENT_MODEL_OPTIONS,
  AGENT_THINKING_OPTIONS,
  type AgentModelSpec,
  type BasicAgentProviderStatus,
  DEFAULT_AGENT_MODEL,
  DEFAULT_AGENT_THINKING,
  DEFAULT_AGENT_WEB_SEARCH,
  DEFAULT_GENERATION_MODE,
  DEFAULT_MEDIA_QUALITY_TIER,
  type DeepSeekThinkingEffort,
  GENERATION_MODE_OPTIONS,
  type GenerationModeSpec,
  getRegisteredAgentProviderStatus,
  MEDIA_QUALITY_TIER_OPTIONS,
  type MediaQualityTier,
  registerAgentProviderStatusGetter,
  resolvePreferredDefaultAgentModel,
};

export type LocaleCode = 'zh-CN' | 'zh-TW' | 'en';
export type ThemeMode = 'dark' | 'light' | 'system';
export type ResolvedTheme = 'dark' | 'light';

const LOCALE_STORAGE_KEY = 'lumen_locale';
const THEME_STORAGE_KEY = 'lumen_theme_mode_v2';
const MEDIA_TIER_STORAGE_KEY = 'lumen_media_quality_tier';
const GENERATION_MODE_STORAGE_KEY = 'lumen_generation_mode';

function readInitialMediaTier(): MediaQualityTier {
  const raw = safeStorageGet(MEDIA_TIER_STORAGE_KEY);
  if (raw === 'auto' || raw === 'economy' || raw === 'quality') {
    return raw;
  }
  return DEFAULT_MEDIA_QUALITY_TIER;
}

function readInitialGenerationMode(): GenerationModeSpec {
  const raw = safeStorageGet(GENERATION_MODE_STORAGE_KEY);
  if (raw === 'smart' || raw === 'manual' || raw === 'auto') {
    return raw;
  }
  return DEFAULT_GENERATION_MODE;
}

function readInitialLocale(): LocaleCode {
  const raw = safeStorageGet(LOCALE_STORAGE_KEY);
  if (raw === 'zh-CN' || raw === 'zh-TW' || raw === 'en') {
    return raw;
  }
  return 'zh-CN';
}

function readInitialThemeMode(): ThemeMode {
  safeStorageRemove('lumen_theme_mode');
  const raw = safeStorageGet(THEME_STORAGE_KEY);
  if (raw === 'dark' || raw === 'light' || raw === 'system') {
    return raw;
  }
  // Default appearance: Crisp Porcelain Light
  return 'light';
}

function getSystemTheme(): ResolvedTheme {
  if (typeof window === 'undefined' || !window.matchMedia) return 'light';
  return window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light';
}

function resolveTheme(mode: ThemeMode): ResolvedTheme {
  return mode === 'system' ? getSystemTheme() : mode;
}

function applyDomPreferences(resolved: ResolvedTheme, locale: LocaleCode) {
  if (typeof document === 'undefined') return;
  const root = document.documentElement;
  root.classList.toggle('dark', resolved === 'dark');
  root.dataset.theme = resolved;
  root.style.colorScheme = resolved;
  root.style.backgroundColor = resolved === 'dark' ? '#06070a' : '#f8f9fc';
  root.lang = locale;
}

const initialLocale = readInitialLocale();
const initialThemeMode = readInitialThemeMode();
const initialResolvedTheme = resolveTheme(initialThemeMode);
applyDomPreferences(initialResolvedTheme, initialLocale);

// Clean up any legacy persisted Agent composer keys so new conversations always start clean
safeStorageRemove('lumen_agent_model');
safeStorageRemove('lumen_agent_thinking_effort');
safeStorageRemove('lumen_agent_web_search');

interface PreferencesState {
  locale: LocaleCode;
  themeMode: ThemeMode;
  resolvedTheme: ResolvedTheme;
  agentModel: AgentModelSpec;
  agentThinkingEffort: DeepSeekThinkingEffort;
  agentWebSearch: boolean;
  mediaQualityTier: MediaQualityTier;
  generationMode: GenerationModeSpec;
  setLocale: (locale: LocaleCode) => void;
  setThemeMode: (mode: ThemeMode) => void;
  setAgentModel: (model: AgentModelSpec) => void;
  setAgentThinkingEffort: (effort: DeepSeekThinkingEffort) => void;
  setAgentWebSearch: (enabled: boolean) => void;
  setMediaQualityTier: (tier: MediaQualityTier) => void;
  hydrateUserMediaTier: (rawTier: unknown) => void;
  setGenerationMode: (mode: GenerationModeSpec) => void;
  hydrateUserGenerationMode: (rawMode: unknown) => void;
  syncAgentModelForProviderStatus: (status: BasicAgentProviderStatus) => void;
  resetAgentComposerDefaults: () => void;
  resetUserSessionPreferences: () => void;
}

export const usePreferencesStore: UseBoundStore<StoreApi<PreferencesState>> =
  getOrCreateDevSingleton('usePreferencesStore', () =>
    create<PreferencesState>()((set, get) => ({
      locale: initialLocale,
      themeMode: initialThemeMode,
      resolvedTheme: initialResolvedTheme,
      agentModel: resolvePreferredDefaultAgentModel(getRegisteredAgentProviderStatus()),
      agentThinkingEffort: DEFAULT_AGENT_THINKING,
      agentWebSearch: DEFAULT_AGENT_WEB_SEARCH,
      mediaQualityTier: readInitialMediaTier(),
      generationMode: readInitialGenerationMode(),

      setLocale: (locale) => {
        safeStorageSet(LOCALE_STORAGE_KEY, locale);
        applyDomPreferences(get().resolvedTheme, locale);
        set({ locale });
      },

      setThemeMode: (themeMode) => {
        safeStorageSet(THEME_STORAGE_KEY, themeMode);
        const resolvedTheme = resolveTheme(themeMode);
        applyDomPreferences(resolvedTheme, get().locale);
        set({ themeMode, resolvedTheme });
      },

      setAgentModel: (agentModel) => set({ agentModel }),

      setAgentThinkingEffort: (agentThinkingEffort) => set({ agentThinkingEffort }),

      setAgentWebSearch: (agentWebSearch) => set({ agentWebSearch }),

      setMediaQualityTier: (tier) => {
        const normalized = normalizeMediaQualityTier(tier);
        safeStorageSet(MEDIA_TIER_STORAGE_KEY, normalized);
        set({ mediaQualityTier: normalized });
      },

      hydrateUserMediaTier: (rawTier) => {
        if (typeof rawTier !== 'string' || !rawTier.trim()) return;
        const normalized = normalizeMediaQualityTier(rawTier);
        safeStorageSet(MEDIA_TIER_STORAGE_KEY, normalized);
        set({ mediaQualityTier: normalized });
      },

      setGenerationMode: (mode) => {
        const normalized = normalizeGenerationMode(mode);
        safeStorageSet(GENERATION_MODE_STORAGE_KEY, normalized);
        set({ generationMode: normalized });
      },

      hydrateUserGenerationMode: (rawMode) => {
        if (typeof rawMode !== 'string' || !rawMode.trim()) return;
        const normalized = normalizeGenerationMode(rawMode);
        safeStorageSet(GENERATION_MODE_STORAGE_KEY, normalized);
        set({ generationMode: normalized });
      },

      syncAgentModelForProviderStatus: (status) => {
        if (!status?.loaded) return;
        const cur = get().agentModel;
        const curIsVolcengine = isVolcengineAgentModel(cur);
        if (!curIsVolcengine && !status.deepseekEnabled && status.arkEnabled) {
          set({ agentModel: 'volcengine:doubao-seed-evolving' });
        } else if (curIsVolcengine && !status.arkEnabled && status.deepseekEnabled) {
          set({ agentModel: DEFAULT_AGENT_MODEL });
        }
      },

      resetAgentComposerDefaults: () =>
        set({
          agentModel: resolvePreferredDefaultAgentModel(getRegisteredAgentProviderStatus()),
          agentThinkingEffort: DEFAULT_AGENT_THINKING,
          agentWebSearch: DEFAULT_AGENT_WEB_SEARCH,
        }),

      resetUserSessionPreferences: () => {
        safeStorageRemove(MEDIA_TIER_STORAGE_KEY);
        safeStorageRemove(GENERATION_MODE_STORAGE_KEY);
        set({
          mediaQualityTier: DEFAULT_MEDIA_QUALITY_TIER,
          generationMode: DEFAULT_GENERATION_MODE,
        });
      },
    })),
  );

// One-way registration so `@/api/agentRuns` reads live preferences without a store <-> api cycle
registerAgentRunDefaultsProvider(() => {
  const s = usePreferencesStore.getState();
  return {
    agentModel: s.agentModel,
    agentThinkingEffort: s.agentThinkingEffort,
    agentWebSearch: s.agentWebSearch,
    mediaQualityTier: s.mediaQualityTier,
  };
});

// Live listener for OS color scheme changes when themeMode === 'system'
runDevSingletonOnce('usePreferencesStore:colorSchemeListener', () => {
  if (typeof window !== 'undefined' && window.matchMedia) {
    const mediaQuery = window.matchMedia('(prefers-color-scheme: dark)');
    const handleChange = () => {
      const state = usePreferencesStore.getState();
      if (state.themeMode === 'system') {
        const nextResolved: ResolvedTheme = mediaQuery.matches ? 'dark' : 'light';
        applyDomPreferences(nextResolved, state.locale);
        usePreferencesStore.setState({ resolvedTheme: nextResolved });
      }
    };
    mediaQuery.addEventListener('change', handleChange);
  }
});
