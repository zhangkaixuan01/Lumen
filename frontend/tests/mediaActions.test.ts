// @vitest-environment jsdom
import { act, createElement } from 'react';
import { createRoot } from 'react-dom/client';
import { afterEach, expect, it, vi } from 'vitest';
import { listVoiceClonesApi, type VoiceCloneRecord } from '@/api/voiceClones';
import { useVoiceCloneList } from '@/components/canvas/nodes/audioVoiceClones';
import { captureMediaTarget } from '@/components/canvas/nodes/shared/mediaTarget';
import { uploadNodeFields } from '@/lib/mediaNodeRules';
import type { MediaNodeData } from '@/types/canvas';

const session = vi.hoisted(() => ({
  user: { id: 'u' }, token: 'test', generation: 1, lockedByAgent: false,
  store: {
    activeCanvasId: 'c', canEditActiveCanvas: true, updateNodeData: vi.fn(),
    nodes: [{ id: 'n', type: 'mediaNode', data: { locked: false, modality: 'audio' } }],
  },
}));
vi.mock('@/store/useCanvasStore', () => ({ useCanvasStore: { getState: () => session.store } }));
vi.mock('@/store/useRuntimeStore', () => ({
  useRuntimeStore: { getState: () => ({ nodeRuntime: { n: { lockedByAgent: session.lockedByAgent } } }) },
}));
vi.mock('@/store/useAuthStore', () => ({
  useAuthStore: Object.assign((select: (s: unknown) => unknown) => select(session), {
    getState: () => session,
  }),
}));
vi.mock('@/store/useNavigationStore', () => ({ getSessionGeneration: () => session.generation, getNavigationSeq: () => 0, bumpNavigationSeq: vi.fn() }));
vi.mock('@/api/voiceClones', () => ({ listVoiceClonesApi: vi.fn() }));

afterEach(() => {
  session.generation++;
  session.lockedByAgent = false;
  session.store.activeCanvasId = 'c';
  vi.resetAllMocks();
  vi.unstubAllGlobals();
});

it('refreshes the open voice menu once and ignores late results from a previous session', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const list = vi.mocked(listVoiceClonesApi);
  let first!: (items: VoiceCloneRecord[]) => void;
  // Leave unexpected calls pending so a fetch loop fails the assertion without hanging.
  list.mockReturnValueOnce(new Promise((resolve) => { first = resolve; }))
    .mockResolvedValueOnce([{ id: 'current', status: 'ready' } as VoiceCloneRecord])
    .mockImplementation(() => new Promise(() => {}));
  function Sample() {
    const { voiceClones } = useVoiceCloneList(true, true, '');
    return voiceClones.map((v) => v.id).join(',');
  }
  const holder = document.createElement('div');
  const root = createRoot(holder);
  try {
    await act(async () => root.render(createElement(Sample)));
    session.generation++;
    await act(async () => root.render(createElement(Sample)));
    expect(holder.textContent).toBe('current');
    await act(async () => first([{ id: 'old', status: 'ready' } as VoiceCloneRecord]));
    expect(holder.textContent).toBe('current');
    expect(list).toHaveBeenCalledTimes(2);
  } finally {
    await act(async () => root.unmount());
  }
});

it('keeps collaborative edits when the upload finishes', () => {
  const initial: MediaNodeData = {
    title: 'Audio', modality: 'audio', executionMode: 'manual', prompt: '', model: 'a', params: { lang: 'en' },
  };
  const live = { ...initial, title: '协作修改', model: 'b', params: { lang: 'zh' } };
  const patch = uploadNodeFields(initial, live, 'voice.wav', false);
  expect(patch).not.toHaveProperty('title');
  expect(patch).not.toHaveProperty('model');
  expect(patch.params).toEqual({ lang: 'zh', is_uploaded: true, source: 'upload' });
  expect(uploadNodeFields(initial, initial, 'voice.wav', false).title).toBe('voice.wav');
});

it('blocks follow-up submissions after a failed save, an account switch or a new lock', async () => {
  const save = session.store.updateNodeData;
  const target = captureMediaTarget('n');
  save.mockRejectedValueOnce(new Error('conflict'));
  await expect(target.save({ prompt: '1' })).rejects.toThrow('conflict');
  expect(target.canReportError()).toBe(true);
  expect(save).toHaveBeenCalledWith('n', { prompt: '1' }, true, { rethrow: true });
  save.mockImplementationOnce(async () => { session.lockedByAgent = true; });
  await expect(target.save({ prompt: '2' })).rejects.toThrow();
  expect(target.canReportError()).toBe(false);
  session.lockedByAgent = false;
  save.mockImplementationOnce(async () => { session.generation++; });
  expect(await target.save({ prompt: '3' })).toBe(false);
  expect(await target.save({ prompt: '4' })).toBe(false);
  expect(target.canReportError()).toBe(false);
  expect(save).toHaveBeenCalledTimes(3);
});
