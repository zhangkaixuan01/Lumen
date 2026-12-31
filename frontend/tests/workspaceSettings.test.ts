// @vitest-environment jsdom
import { act, createElement } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import * as api from '@/lib/api';
import { SettingsModal } from '@/components/settings/SettingsModal';
import { useProviderCheck } from '@/components/settings/useProviderCheck';
import { TeamMembersModal } from '@/components/common/TeamMembersModal';
import { useAuthStore } from '@/store/useAuthStore';
import { useCanvasStore } from '@/store/useCanvasStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import type { GenerationAutonomy, TeamItem } from '@/types/canvas';

vi.mock('@/store/useCanvasStore', async () => {
  const { create } = await import('zustand');
  return {
    useCanvasStore: create(() => ({
      activeCanvasId: 'canvas', currentView: 'canvas', canEditActiveCanvas: true, canvasSettings: {},
    })),
  };
});

let root: Root;
const originalClipboard = Object.getOwnPropertyDescriptor(navigator, 'clipboard');
beforeEach(() => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  root = createRoot(document.createElement('div'));
});
afterEach(() => {
  act(() => root.unmount());
  useAuthStore.setState({ token: null, user: null });
  useRuntimeStore.getState().openSettingsModal(false);
  localStorage.clear();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  if (originalClipboard) Object.defineProperty(navigator, 'clipboard', originalClipboard);
  else Reflect.deleteProperty(navigator, 'clipboard');
});

function button(label: string) {
  const btn = [...document.querySelectorAll('button')].find(
    (el) => el.textContent?.trim() === label || el.getAttribute('aria-label') === label,
  );
  if (!btn) throw Error('Missing control ' + label);
  return btn;
}

function preferences(account: GenerationAutonomy, canvas?: GenerationAutonomy, editable = true) {
  const user = { id: 'user', username: 'user', nickname: 'User', preferences: { generation_mode: account } };
  useAuthStore.getState().setSession('fake', user);
  const patch = vi.spyOn(api, 'updateUserPreferencesApi').mockImplementation(async (changes) => ({
    ...user, preferences: { ...user.preferences, ...changes },
  }));
  const update = vi.fn().mockResolvedValue(true);
  useCanvasStore.setState({
    activeCanvasId: 'canvas', canEditActiveCanvas: editable,
    canvasSettings: { generation_mode: canvas }, updateCanvasSettings: update,
  });
  useRuntimeStore.getState().openSettingsModal(true, 'preferences');
  act(() => root.render(createElement(SettingsModal)));
  return { patch, update };
}

it.each([
  ['smart', 'auto', true], ['manual', 'smart', true],
  ['manual', undefined, true], ['auto', 'smart', false],
] as const)('patches watermark only with account=%s, canvas=%s, editable=%s', async (account, canvas, editable) => {
  const { patch, update } = preferences(account, canvas, editable);
  act(() => button('附加 AI 水印').click());
  await act(async () => button('保存').click());
  expect(patch).toHaveBeenCalledWith({ ai_watermark: true });
  expect(update).not.toHaveBeenCalled();
  expect(useAuthStore.getState().user?.preferences?.generation_mode).toBe(account);
});

it('saves an explicit mode once and retries only a failed canvas sync', async () => {
  const { patch, update } = preferences('smart', 'auto');
  expect(button('确认后生成').getAttribute('role')).toBe('radio');
  expect(button('确认后生成').getAttribute('aria-checked')).toBe('true');
  update.mockResolvedValueOnce(false);
  act(() => button('只写参数').click());
  await act(async () => button('保存').click());
  expect(patch).toHaveBeenCalledWith({ generation_mode: 'manual' });
  expect(document.body.textContent).toContain('个人默认已保存');
  await act(async () => button('保存').click());
  expect(patch).toHaveBeenCalledOnce();
  expect(update).toHaveBeenCalledTimes(2);
  expect(update).toHaveBeenCalledWith({ generation_mode: 'manual' });
});

it('keeps an explicit watermark draft without writing back stale defaults after a same-user refresh', async () => {
  const { patch, update } = preferences('smart', 'auto');
  const replacePreferences = (budget: number) => {
    act(() => useAuthStore.getState().setSession('fake', {
      ...useAuthStore.getState().user!,
      preferences: {
        custom_instructions: 'Updated ' + budget, agent_budget_cny: budget, agent_thinking_effort: 'high',
        learn_from_generations: false, generation_mode: 'manual', media_tier: 'quality',
      },
    }));
  };
  replacePreferences(13);
  expect(button('保存').disabled).toBe(true);
  act(() => button('附加 AI 水印').click());
  replacePreferences(17);
  expect(document.querySelector('textarea')?.value).toBe('Updated 17');
  await act(async () => button('保存').click());
  expect(patch).toHaveBeenCalledExactlyOnceWith({ ai_watermark: true });
  expect(update).not.toHaveBeenCalled();
});

it('does not sync an explicit mode into a canvas opened while the preference save is in flight', async () => {
  const { patch, update } = preferences('smart', 'auto');
  const reply = Promise.withResolvers<api.AuthUser>();
  patch.mockReturnValueOnce(reply.promise);
  act(() => button('只写参数').click());
  act(() => button('保存').click());
  act(() => useCanvasStore.setState({ activeCanvasId: 'other' }));
  await act(async () => reply.resolve({ ...useAuthStore.getState().user!, preferences: { generation_mode: 'manual' } }));
  expect(update).not.toHaveBeenCalled();
});

it('asks before discarding a dirty form and permits returning to edit', () => {
  const { patch } = preferences('smart', 'auto');
  act(() => button('附加 AI 水印').click());
  act(() => button('取消').click());
  act(() => button('继续编辑').click());
  expect(button('保存').disabled).toBe(false);
  act(() => button('关闭设置').click());
  act(() => button('放弃修改').click());
  expect(useRuntimeStore.getState().settingsModalOpen).toBe(false);
  expect(patch).not.toHaveBeenCalled();
});

it('drops successful and in-flight provider checks after endpoint, key, clear, or save', async () => {
  const request = vi.fn(async () => 'checked');
  let check!: ReturnType<typeof useProviderCheck<[], string>>;
  function Probe({ draft }: { draft: unknown[] }) {
    check = useProviderCheck(request, 'failure', draft);
    return null;
  }
  const draft = (...draft: unknown[]) => act(() => root.render(createElement(Probe, { draft })));
  draft('A', 'region1', false);
  await act(async () => { await check.run(); });
  expect(check.result).toBe('checked');
  draft('B', 'region1', false);
  expect(check.result).toBeNull();
  for (const next of [['B', 'region2', false], ['', 'region2', true], null]) {
    const late = Promise.withResolvers<string>();
    request.mockReturnValueOnce(late.promise);
    act(() => { void check.run(); });
    if (next) draft(...next);
    else act(() => check.invalidate());
    await act(async () => late.resolve('stale'));
    expect(check).toMatchObject({ result: null, loading: false, error: '' });
  }
});

it.each(['missing', 'rejected', 'success'])('shows clipboard result only after actual write (%s)', async (mode) => {
  vi.spyOn(api, 'fetchTeamMembersApi').mockResolvedValue([]);
  const team = { id: 'team', name: 'Test', invite_code: 'sample', role: 'owner' } as TeamItem;
  const writeText = vi.fn(async () => { if (mode === 'rejected') throw Error('denied'); });
  Object.defineProperty(navigator, 'clipboard', {
    configurable: true, value: mode === 'missing' ? undefined : { writeText },
  });
  await act(async () => root.render(createElement(TeamMembersModal, { open: true, team, onClose: vi.fn() })));
  await act(async () => button('复制邀请码').click());
  if (mode === 'success') {
    expect(writeText).toHaveBeenCalledWith('sample');
    expect(document.body.textContent).toContain('已复制');
  } else {
    expect(document.body.textContent).toContain('手动复制');
    expect(document.body.textContent).not.toContain('已复制');
  }
});

it('clears real Ark probe results and the saved-status summary as soon as the credential is edited', async () => {
  const voices = await import('@/api/voiceClones');
  vi.spyOn(voices, 'listVoiceClonesApi').mockResolvedValue([]);
  vi.spyOn(api, 'fetchProviderSettingsApi').mockResolvedValue({
    fields: { volcengine_ark_api_key: { configured: true, value: 'masked' } },
    deepseek_enabled: false, ark_enabled: true, speech_enabled: false, dashscope_enabled: false,
  });
  vi.spyOn(api, 'checkVolcengineModelsApi').mockResolvedValue({
    checked_at: '', open_management_url: '',
    models: [{ model_id: 'fake', category: 'image', label: 'Model from A', status: 'available', detail: '' }],
  });
  useRuntimeStore.getState().openSettingsModal(true, 'providers');
  await act(async () => root.render(createElement(SettingsModal)));
  expect(document.querySelector('button button')).toBeNull();
  await act(async () => button('检测模型开通').click());
  expect(document.body.textContent).toContain('Model from A');
  const input = document.querySelector<HTMLInputElement>('[name="lumen_api_token_volcengine_ark_api_key"]')!;
  act(() => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(input, 'draft-B');
    input.dispatchEvent(new Event('input', { bubbles: true }));
  });
  expect(document.body.textContent).not.toContain('Model from A');
  expect(document.body.textContent).not.toContain('个模型已开通');
  expect(document.body.textContent).toContain('配置已修改 · 请重新检测');
});

it('saves the requested provider without launching until explicit confirmation', async () => {
  const { usePreferencesStore } = await import('@/store/usePreferencesStore');
  const voices = await import('@/api/voiceClones');
  vi.spyOn(voices, 'listVoiceClonesApi').mockResolvedValue([]);
  usePreferencesStore.setState({ agentModel: 'deepseek:deepseek-flash' });
  const initial = {
    fields: {},
    deepseek_enabled: false,
    ark_enabled: false,
    speech_enabled: false,
    dashscope_enabled: false,
  };
  vi.spyOn(api, 'fetchProviderSettingsApi').mockResolvedValue(initial);
  const update = vi.spyOn(api, 'updateProviderSettingsApi').mockResolvedValue({
    ...initial,
    deepseek_enabled: true,
    fields: { deepseek_api_key: { configured: true, value: 'masked' } },
  });
  const run = vi.fn();
  useRuntimeStore.getState().setPendingByokAction(run);
  useRuntimeStore.getState().openSettingsModal(true, 'providers');
  await act(async () => root.render(createElement(SettingsModal)));
  const selector = '[name="lumen_api_token_volcengine_ark_api_key"]';
  expect(document.querySelector(selector)).toBeNull();
  await act(async () => button('查看其他可选服务').click());
  expect(document.querySelector(selector)).not.toBeNull();
  await act(async () => button('只看本次所需').click());
  const field = document.querySelector<HTMLInputElement>('[name="lumen_api_token_deepseek_api_key"]')!;
  act(() => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(field, 'fixture');
    field.dispatchEvent(new Event('input', { bubbles: true }));
  });
  await act(async () => button('保存').click());
  expect(update).toHaveBeenCalledTimes(1);
  expect(run).not.toHaveBeenCalled();
  await act(async () => button('继续本次创作').click());
  expect(run).toHaveBeenCalledTimes(1);
  expect(useRuntimeStore.getState().pendingByokAction).toBeNull();
});
