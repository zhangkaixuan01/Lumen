import { useCallback } from 'react';
import { usePreferencesStore, type LocaleCode } from '@/store/usePreferencesStore';

export function localeText(locale: LocaleCode, cn: string, tw: string, en: string) {
  return locale === 'en' ? en : locale === 'zh-TW' ? tw : cn;
}

export function useCopy() {
  const locale = usePreferencesStore((s) => s.locale);
  return useCallback((cn: string, tw: string, en: string) => localeText(locale, cn, tw, en), [locale]);
}

// Use only on interface literals. Titles, prompts, and provider payloads are user data.
export function makeLabels<T extends Record<string, [string, string]>>(labels: T) {
  return (key: keyof T & string) =>
    localeText(usePreferencesStore.getState().locale, key, labels[key][0], labels[key][1]);
}
