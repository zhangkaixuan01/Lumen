import type { ProviderSettingKey, ProviderSettingsData } from '@/api/settings';

export type KlingAuthMode = 'api_key' | 'ak_sk';
type Edits = Partial<Record<ProviderSettingKey, string>>;

const ALL_PROVIDER_SETTING_KEYS: readonly ProviderSettingKey[] = [
  'deepseek_api_key',
  'volcengine_ark_api_key',
  'volcengine_speech_api_key',
  'volcengine_speech_app_id',
  'volcengine_speech_access_token',
  'volcengine_icl_speaker_id',
  'dashscope_api_key',
  'dashscope_endpoint',
  'minimax_api_key',
  'kling_api_key',
  'kling_access_key',
  'kling_secret_key',
];

export function providerEdits(
  data: ProviderSettingsData | null, drafts: Edits, cleared: Set<ProviderSettingKey>, klingAuthMode: KlingAuthMode,
) {
  const patch: Partial<Record<ProviderSettingKey, string>> = {};
  for (const k of ALL_PROVIDER_SETTING_KEYS) {
    if (cleared.has(k)) {
      patch[k] = '';
      continue;
    }
    if (klingAuthMode === 'ak_sk' && k === 'kling_api_key') {
      continue;
    }
    if (
      klingAuthMode === 'api_key' &&
      (k === 'kling_access_key' || k === 'kling_secret_key')
    ) {
      continue;
    }
    const draft = (drafts[k] ?? '').trim();
    // Masked values are placeholders. They must not trigger a change of authentication mode.
    if (draft && !draft.includes('••••') && !/^•+$/.test(draft)) patch[k] = draft;
  }

  const unreadable = ALL_PROVIDER_SETTING_KEYS.filter(k => data?.fields[k]?.unreadable);
  const implicit = new Set<ProviderSettingKey>();
  const removeOtherMode = (key: ProviderSettingKey) => {
    if (!cleared.has(key)) implicit.add(key);
    patch[key] = '';
  };
  const hasValue = (key: ProviderSettingKey) =>
    key in patch ? Boolean(patch[key]) : Boolean(data?.fields[key]?.configured);
  const pairTouched = 'kling_access_key' in patch || 'kling_secret_key' in patch;
  const hasPairDraft = Boolean(patch.kling_access_key || patch.kling_secret_key);
  // Allow clearing an unreadable field on its own without also discarding its readable partner.
  const changingPair = hasPairDraft || (['kling_access_key', 'kling_secret_key'] as const)
    .some(key => cleared.has(key) && !unreadable.includes(key));
  const incomplete = pairTouched && changingPair && !patch.kling_api_key &&
    hasValue('kling_access_key') !== hasValue('kling_secret_key');

  if (patch.kling_api_key) {
    removeOtherMode('kling_access_key');
    removeOtherMode('kling_secret_key');
  } else if (hasPairDraft && !incomplete &&
    (data?.fields.kling_api_key?.configured || data?.fields.kling_api_key?.unreadable)) {
    removeOtherMode('kling_api_key');
  }

  const affected = unreadable.filter(k => k in patch);
  return { patch, incomplete, unreadable, affected, implicit };
}
