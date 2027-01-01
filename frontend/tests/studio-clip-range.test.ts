// @vitest-environment jsdom
import { act, createElement } from 'react';
import { createRoot } from 'react-dom/client';
import { expect, it, vi } from 'vitest';
import { clipAudioNodeApi, clipVideoNodeApi } from '@/lib/api';
import { AudioStudioModal } from '@/components/canvas/studios/AudioStudioModal';
import { VideoStudioModal } from '@/components/canvas/studios/VideoStudioModal';
import { useCanvasStore } from '@/store/useCanvasStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';

vi.mock('@/lib/api', async (original) => ({
  ...await original<typeof import('@/lib/api')>(),
  clipAudioNodeApi: vi.fn(),
  clipVideoNodeApi: vi.fn(),
}));

it.each([
  ['audio', false], ['video', false], ['audio', true], ['video', true],
] as const)('uses late %s metadata without losing the export range (edited=%s)', async (modality, edited) => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const renderErrors = vi.spyOn(console, 'error');
  const root = createRoot(document.createElement('div'));
  const audio = modality === 'audio';
  const api = audio ? vi.mocked(clipAudioNodeApi) : vi.mocked(clipVideoNodeApi);
  try {
    useCanvasStore.setState({
      activeCanvasId: 'c', canEditActiveCanvas: true, edges: [],
      nodes: [{
        id: 'media', type: 'mediaNode', position: { x: 0, y: 0 },
        data: {
          modality, title: '素材', prompt: '', executionMode: 'manual',
          output: { url: audio ? 'source.wav' : 'source.mp4', duration: audio ? 3.5 : 4 },
        },
      }],
    });
    if (audio) useRuntimeStore.getState().openAudioStudio('media', 'trim');
    else useRuntimeStore.getState().openVideoStudio('media', 'trim');
    await act(async () => root.render(createElement(audio ? AudioStudioModal : VideoStudioModal)));
    const element = document.querySelector<HTMLMediaElement>(modality)!;
    if (edited) {
      const step = (name: string, key: string) => act(async () => {
        document.querySelector('input[aria-label="' + name + '秒"]')!.dispatchEvent(
          new KeyboardEvent('keydown', { key, shiftKey: true, bubbles: true }),
        );
      });
      await step('入点', 'ArrowRight');
      await step('出点', 'ArrowLeft');
    }
    const actual = audio ? 3.54 : 4.042;
    Object.defineProperty(element, 'duration', { value: actual });
    await act(async () => element.dispatchEvent(new Event('loadedmetadata')));
    expect(document.body.textContent).toContain(String(actual));
    const label = audio ? '导出精修副本' : '导出修剪副本';
    const button = Array.from(document.querySelectorAll('button')).find(b => b.textContent?.includes(label));
    expect(button, label).toBeDefined();
    api.mockRejectedValueOnce(new Error('offline'));
    await act(async () => button!.click());
    const payload = api.mock.calls[0][1];
    expect(payload.start_sec).toBe(edited ? 1 : 0);
    if (edited) expect(payload.end_sec).toBe(audio ? 2.5 : 3);
    else expect(payload).not.toHaveProperty('end_sec');
    if (!audio) expect(document.body.textContent).toContain('重新编码');
    expect(renderErrors.mock.calls.flat().join(' ')).not.toContain('same key');
  } finally {
    renderErrors.mockRestore();
    await act(async () => root.unmount());
    useRuntimeStore.getState().openAudioStudio(null);
    useRuntimeStore.getState().openVideoStudio(null);
    vi.unstubAllGlobals();
    vi.resetAllMocks();
  }
});

it.each(['audio', 'video'] as const)('keeps %s edits safe on load failure, revocation and a late result', async modality => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const root = createRoot(document.createElement('div'));
  const audio = modality === 'audio';
  const api = audio ? vi.mocked(clipAudioNodeApi) : vi.mocked(clipVideoNodeApi);
  const label = audio ? '导出精修副本' : '导出修剪副本';
  const submit = () => Array.from(document.querySelectorAll('button')).find(b => b.textContent?.includes(label))!;
  const panel = () => audio ? useRuntimeStore.getState().audioStudioNodeId : useRuntimeStore.getState().videoStudioNodeId;
  const changeSource = (version: number) => useCanvasStore.setState({
    nodes: [{ id: 'media', type: 'mediaNode', position: { x: 0, y: 0 },
      data: { modality, title: '片段', prompt: '', executionMode: 'manual',
        output: { url: audio ? '/source.wav' : '/source.mp4', object_key: modality + '-file', active_version: version } } }],
  });
  try {
    useCanvasStore.setState({ activeCanvasId: 'c', canEditActiveCanvas: true, edges: [] });
    changeSource(1);
    if (audio) useRuntimeStore.getState().openAudioStudio('media', 'trim');
    else useRuntimeStore.getState().openVideoStudio('media', 'trim');
    await act(async () => root.render(createElement(audio ? AudioStudioModal : VideoStudioModal)));
    const file = document.querySelector(modality)!;
    await act(async () => file.dispatchEvent(new Event('error')));
    expect(document.body.textContent).toContain('源文件无法预览');
    const retry = Array.from(document.querySelectorAll('button')).find(b => b.textContent === '重新加载');
    await act(async () => retry!.click());
    expect(document.querySelector(modality)).not.toBe(file);
    expect(document.body.textContent).not.toContain('源文件无法预览');
    expect(document.body.textContent).toContain('时长待核');

    for (const cause of ['role', 'version']) {
      let release!: () => void;
      const pending = new Promise<never>((_, reject) => { release = () => reject(new Error('旧请求失败')); });
      api.mockReturnValueOnce(pending);
      await act(async () => submit().click());
      const [, payload, signal] = api.mock.calls.at(-1)!;
      expect(payload.expected_source).toMatchObject({ active_version: 1, object_key: modality + '-file' });
      expect(payload.expected_source).not.toHaveProperty('url');
      expect(signal?.aborted).toBe(false);
      if (cause === 'role') await act(async () => useCanvasStore.setState({ canEditActiveCanvas: false }));
      else await act(async () => changeSource(2));
      expect(signal?.aborted).toBe(true);
      await act(async () => release());
      expect(panel()).toBe('media');
      expect(document.body.textContent).not.toContain('旧请求失败');
      if (cause === 'role') {
        expect(submit().disabled).toBe(true);
        await act(async () => useCanvasStore.setState({ canEditActiveCanvas: true }));
        expect(submit().disabled).toBe(false);
      } else {
        expect(document.querySelector('[role="alertdialog"]')?.textContent).toContain('来源素材已更新');
        expect(document.querySelector('[data-studio-toolbar]')?.closest('[inert]')).toBeTruthy();
      }
    }
  } finally {
    await act(async () => root.unmount());
    useRuntimeStore.getState().openAudioStudio(null);
    useRuntimeStore.getState().openVideoStudio(null);
    vi.unstubAllGlobals();
    vi.resetAllMocks();
  }
});
