import { describe, expect, test } from 'vitest';
import { providerEdits } from '../src/components/settings/providerEdits';
import { passwordLength } from '../src/lib/passwordPolicy';
import type { ProviderSettingsData } from '../src/api/settings';

const unreadable = { configured: false, value: '', unreadable: true };
const data: ProviderSettingsData = {
  fields: { kling_access_key: unreadable, kling_secret_key: unreadable, deepseek_api_key: unreadable },
  ark_enabled: false, deepseek_enabled: false, speech_enabled: false, dashscope_enabled: false,
};

describe('5B installation', () => {
  test('password length counts Unicode code points without trimming or normalization', () => {
    expect(passwordLength('🌿'.repeat(128))).toBe(128);
    expect(passwordLength(' e\u0301 ')).toBe(4);
  });

  test('masked keys and drafts in the inactive mode cannot clear saved credentials', () => {
    const drafts = { kling_api_key: ' xxxx••••••yyyy ', kling_access_key: 'hidden', deepseek_api_key: '••' };
    expect(providerEdits(data, drafts, new Set(), 'api_key').patch).toEqual({});
    expect(providerEdits(data, { minimax_api_key: 'new' }, new Set(), 'api_key').affected).toEqual([]);
  });

  test('both Kling authorization modes account for implicit removals', () => {
    const key = providerEdits(data, { kling_api_key: 'new' }, new Set(), 'api_key');
    expect(key.affected).toEqual(['kling_access_key', 'kling_secret_key']);
    expect([...key.implicit]).toEqual(key.affected);
    const saved = { ...data, fields: { kling_api_key: unreadable } };
    const draft = { kling_access_key: 'ak' };
    expect(providerEdits(saved, draft, new Set(), 'ak_sk').incomplete).toBe(true);
    const pair = providerEdits(saved, { ...draft, kling_secret_key: 'sk' }, new Set(), 'ak_sk');
    expect(pair.affected).toEqual(['kling_api_key']);
    expect(pair.patch.kling_api_key).toBe('');
  });

  test('explicit removal of one damaged field does not discard its readable partner', () => {
    const saved = { ...data, fields: { ...data.fields, kling_secret_key: { configured: true, value: '••' } } };
    const remove = providerEdits(saved, {}, new Set(['kling_access_key']), 'ak_sk');
    expect(remove.incomplete).toBe(false);
    expect(remove.affected).toEqual(['kling_access_key']);
    expect(remove.patch).toEqual({ kling_access_key: '' });
    expect(remove.implicit.size).toBe(0);
  });
});
