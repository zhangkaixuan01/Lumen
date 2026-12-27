// @vitest-environment jsdom
import { act, createElement } from 'react';
import { createRoot } from 'react-dom/client';
import { expect, it, vi } from 'vitest';
import { clipAudioNodeApi } from '@/lib/api';
import { AudioStudioModal } from '@/components/canvas/studios/AudioStudioModal';
import { useCanvasStore } from '@/store/useCanvasStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';

vi.mock('@/lib/api', async (original) => ({
  ...await original<typeof import('@/lib/api')>(),
  clipAudioNodeApi: vi.fn(),
}));

it.each([
  { transcript: '寄给明天' },
  { transcript: '旧文案', subtitle_text: '寄给明天', subtitle_srt: '1\n00:00:00,240 --> 00:00:01,130\n寄给明天' },
])('shows the cost warning, reuses timing until edited and keeps a failed extraction editable ($transcript)', async (output) => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const root = createRoot(document.createElement('div'));
  const original = '寄给明天';
  const api = vi.mocked(clipAudioNodeApi);
  const submit = async (label: string) => {
    const button = Array.from(document.querySelectorAll('button')).find(b => b.textContent?.includes(label));
    expect(button).toBeDefined();
    await act(async () => button!.click());
  };
  try {
    useCanvasStore.setState({
      activeCanvasId: 'c', canEditActiveCanvas: true, edges: [],
      nodes: [{
        id: 'voice', type: 'mediaNode', position: { x: 0, y: 0 },
        data: {
          modality: 'audio', title: '配音', prompt: '旁白', executionMode: 'manual',
          output: { url: 'voice.wav', ...output, duration: 3.54 },
        },
      }],
    });
    useRuntimeStore.getState().openAudioStudio('voice', 'subtitles');
    await act(async () => root.render(createElement(AudioStudioModal)));
    expect(document.body.textContent).toContain('可能调用模型并产生费用');
    const input = document.querySelector<HTMLTextAreaElement>('textarea[aria-label="字幕台词或 SRT"]')!;
    expect(input.value).toBe(original);
    api.mockRejectedValueOnce(new Error('字幕时间轴异常，未写入画布'));
    await submit('生成相连 SRT 字幕节点');
    expect(api.mock.calls[0][1]).toEqual({ mode: 'extract_subtitles', dialogue_hint: null, save_to_canvas: true });
    expect(document.querySelector('[role=alert]')?.textContent).toContain('未写入画布');
    expect(input.value).toBe(original);
    api.mockResolvedValueOnce({ url: null, node_id: null, duration_seconds: 3.54, size_bytes: 0 });
    await submit('重试提取字幕');
    expect(document.querySelector('[role=alert]')?.textContent).toContain('未收到有效的字幕节点');
    const revised = '1\n00:00:00,240 --> 00:00:01,130\n寄给明天';
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')!.set!.call(input, revised);
      input.dispatchEvent(new Event('input', { bubbles: true }));
    });
    expect(document.querySelector('[role=alert]')).toBeNull();
    api.mockRejectedValueOnce(new Error('retry'));
    await submit('生成相连 SRT 字幕节点');
    expect(api.mock.calls[2][1].dialogue_hint).toBe(revised);
    expect(useRuntimeStore.getState().audioStudioNodeId).toBe('voice');
  } finally {
    await act(async () => root.unmount());
    useRuntimeStore.getState().openAudioStudio(null);
    vi.unstubAllGlobals();
    vi.resetAllMocks();
  }
});
