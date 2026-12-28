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

it.each(['audio', 'video'] as const)('uses metadata without rounding the default %s export tail', async (modality) => {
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
    const actual = audio ? 3.54 : 4.042;
    Object.defineProperty(element, 'duration', { value: actual });
    await act(async () => element.dispatchEvent(new Event('loadedmetadata')));
    expect(document.body.textContent).toContain(String(actual));
    const label = audio ? '导出精修副本' : '导出修剪片段';
    const button = Array.from(document.querySelectorAll('button')).find(b => b.textContent?.includes(label));
    expect(button, label).toBeDefined();
    api.mockRejectedValueOnce(new Error('offline'));
    await act(async () => button!.click());
    const payload = api.mock.calls[0][1];
    expect(payload.start_sec).toBe(0);
    expect(payload).not.toHaveProperty('end_sec');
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
