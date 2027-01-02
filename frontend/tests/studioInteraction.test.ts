// @vitest-environment jsdom
import { ReactFlowProvider } from '@xyflow/react';
import { act, createElement, type ComponentType } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { useCanvasStore } from '@/store/useCanvasStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import { AudioMediaNode } from '@/components/canvas/nodes/AudioMediaNode';
import { VideoMediaNode } from '@/components/canvas/nodes/VideoMediaNode';
import { ImageMediaNode } from '@/components/canvas/nodes/ImageMediaNode';
import { TextMediaNode } from '@/components/canvas/nodes/TextMediaNode';
import { FullscreenMediaModal } from '@/components/canvas/studios/FullscreenMediaModal';
import { ImageStudioModal } from '@/components/canvas/studios/ImageStudioModal';
import * as studioActions from '@/components/canvas/studios/studioActions';
import * as mediaTools from '@/lib/mediaTools';
import { AudioStudioModal } from '@/components/canvas/studios/AudioStudioModal';
import { saveFullscreenText } from '@/components/canvas/studios/saveFullscreenText';
import { isUploadedMedia, versionOutput } from '@/lib/mediaNodeRules';
import type { LumenMediaNode, NodeModality } from '@/types/canvas';

// Keep the node and actual composer actions mounted without a ReactFlow viewport portal.
vi.mock('@xyflow/react', async (original) => ({
  ...await original<typeof import('@xyflow/react')>(),
  NodeToolbar: ({ children }: { children: React.ReactNode }) => children,
}));

const initial = useCanvasStore.getState();
const runtime = useRuntimeStore.getState();
let host: HTMLElement;
let root: Root;

function node(modality: NodeModality, locked = false): LumenMediaNode {
  return {
    id: 'n', selected: true, type: 'mediaNode', position: { x: 0, y: 0 },
    data: { title: '测试', executionMode: 'manual', prompt: 'previous', modality, locked },
  };
}

beforeEach(() => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new Error('offline')));
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} });
  useCanvasStore.setState({ activeCanvasId: 'c', canEditActiveCanvas: true, edges: [] });
  useRuntimeStore.setState({ nodeRuntime: {}, showToast: vi.fn() });
  host = document.createElement('div');
  document.body.append(host);
  root = createRoot(host);
});

afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
  useCanvasStore.setState(initial);
  useRuntimeStore.setState(runtime);
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

function type(input: HTMLTextAreaElement, value: string) {
  Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')!.set!.call(input, value);
  input.dispatchEvent(new Event('input', { bubbles: true }));
}

it('preserves an entered size when the image loads and reapplies the actual aspect ratio when locked', async () => {
  const image = node('image');
  image.data.output = { url: '/photo.png', width: 400, height: 400 };
  useCanvasStore.setState({ nodes: [image] });
  useRuntimeStore.getState().openImageStudio('n', 'resize');
  await act(async () => root.render(createElement(ImageStudioModal)));
  const [width, height] = document.querySelectorAll<HTMLInputElement>('.lm-studio-layout input[type=number]');
  const lock = document.querySelector<HTMLButtonElement>('[aria-label="保持原始宽高比"]')!;
  const enter = (field: HTMLInputElement, value: string) => act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(field, value);
    field.dispatchEvent(new Event('input', { bubbles: true }));
  });
  await enter(width, '320');
  const img = document.querySelector<HTMLImageElement>('.lm-studio-image img')!;
  Object.defineProperties(img, {
    complete: { value: true }, naturalWidth: { value: 640 }, naturalHeight: { value: 360 },
  });
  await act(async () => img.dispatchEvent(new Event('load')));
  expect([width.value, height.value]).toEqual(['320', '180']);
  await act(async () => lock.click());
  await enter(height, '270');
  expect([width.value, height.value]).toEqual(['320', '270']);
  await act(async () => lock.click());
  expect([width.value, height.value]).toEqual(['480', '270']);
});

it.each([
  ['text', TextMediaNode], ['image', ImageMediaNode], ['audio', AudioMediaNode], ['video', VideoMediaNode],
] as const)('does not reuse the saved %s prompt after clearing and pressing Enter before blur', async (modality, component) => {
  const n = node(modality);
  useRuntimeStore.setState({ providerStatus: { ...runtime.providerStatus, loaded: true,
    arkEnabled: true, speechEnabled: true, deepseekEnabled: true } });
  const edit = vi.fn(async () => {});
  useCanvasStore.setState({ nodes: [n], updateNodeData: edit });
  await act(async () => {
    root.render(createElement(ReactFlowProvider, {
      initialNodes: [n],
      children: createElement(component as ComponentType<any>, { ...n, positionAbsoluteX: 0, positionAbsoluteY: 0 }),
    }));
  });
  const input = [...document.querySelectorAll('textarea')].find(field => field.value === 'previous')!;
  expect(input).toBeDefined();
  await act(async () => { input.focus(); type(input, ''); });
  expect(input.value).toBe('');
  edit.mockClear();
  vi.mocked(fetch).mockClear();
  await act(async () => {
    input.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));
  });
  expect(edit).not.toHaveBeenCalled();
  expect(fetch).not.toHaveBeenCalled();
  expect(useRuntimeStore.getState().nodeRuntime.n?.status).not.toBe('generating');
  await act(async () => type(input, 'new prompt'));
  await act(async () => {
    input.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', isComposing: true, bubbles: true }));
  });
  expect(edit).not.toHaveBeenCalled();
  expect(fetch).not.toHaveBeenCalled();
  // Positive control. A disabled composer would otherwise pass both checks.
  edit.mockRejectedValueOnce(new Error('offline'));
  await act(async () => {
    input.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));
  });
  expect(edit).toHaveBeenCalledWith('n', expect.objectContaining({ prompt: 'new prompt' }), true, expect.anything());
});

it('keeps a locked text version in a read-only preview without mutating the node', async () => {
  const n = node('text', true);
  n.data.output = { active_version: 2, text: 'second', versions: ['first', 'second'].map((text, i) => ({
    text, version: i + 1, prompt: text, created_at: 'today',
  })) };
  useCanvasStore.setState({ nodes: [n] });
  expect(await useCanvasStore.getState().switchNodeActiveVersion('n', 1)).toBe(false);
  useRuntimeStore.getState().openFullscreenNode('n', false, 1);
  await act(async () => root.render(createElement(FullscreenMediaModal)));
  expect(document.querySelector('[contenteditable=false]')?.textContent).toContain('first');
  expect(document.body.textContent).not.toContain('设为主版');
  expect(document.body.textContent).toContain('另存 v1 为新节点');
  await act(async () => useCanvasStore.setState({ canEditActiveCanvas: false }));
  expect(document.body.textContent).not.toContain('另存 v1 为新节点');
  expect(document.body.textContent).not.toContain('设为主版');
  expect(useCanvasStore.getState().splitVersionToNewNode('n', n.data.output!.versions![0])).toBeNull();
  expect(useCanvasStore.getState().nodes[0].data).toEqual(n.data);
  expect(fetch).not.toHaveBeenCalled();
});

it('uses the acknowledged version identity and edited snapshot for the next text autosave', async () => {
  const n = node('text');
  n.data.output = { active_version: 2, active_version_id: 'stale', text: 'second', versions_trimmed: true };
  useCanvasStore.setState({ nodes: [n] });
  const versions = ['first', 'edited'].map((text, i) => ({
    id: String(i + 1), version: i + 1, text, created_at: 'today', prompt: 'prompt',
  }));
  vi.mocked(fetch).mockResolvedValueOnce(Response.json({
    id: 'n', output: { active_version: 2, active_version_id: '2', text: 'edited', versions },
  }));
  const receipt = await saveFullscreenText('n', 'edited', { version: 2, versionId: 'stale', text: 'second' });
  expect(receipt).toEqual({ version: 2, versionId: '2', text: 'edited' });
  expect(useCanvasStore.getState().nodes[0].data.output).toMatchObject({ versions, active_version_id: '2', versions_trimmed: false });
  expect(JSON.parse(String(vi.mocked(fetch).mock.calls[0][1]?.body)).output).toEqual({text: 'edited'});
});

it.each(['user', 'agent', 'viewer'] as const)('guards version writes under a %s lock', async (kind) => {
  const n = node('image', kind === 'user');
  n.data.output = { active_version: 2, versions: [{ version: 1, prompt: 'other', created_at: 'today' }] };
  useCanvasStore.setState({ nodes: [n], canEditActiveCanvas: kind !== 'viewer' });
  if (kind === 'agent') useRuntimeStore.getState().setNodeRuntime('n', { lockedByAgent: true });
  expect(await useCanvasStore.getState().switchNodeActiveVersion('n', 1)).toBe(false);
  expect(useCanvasStore.getState().nodes[0].data).toEqual(n.data);
  expect(fetch).not.toHaveBeenCalled();
});

it.each(['image', 'audio', 'video'] as const)('restores the %s generation controls when returning from an upload', async modality => {
  const n = node(modality);
  const generated = { version: 1, prompt: 'original', model_id: 'model', created_at: '', url: 'original' };
  const uploaded = { version: 2, prompt: '本地上传: file', source: 'upload', asset_id: 'asset', created_at: '', url: 'file' };
  const history = { versions: [generated, uploaded] };
  n.data.output = versionOutput(uploaded, history);
  n.data.params = { is_uploaded: true, source: 'upload', custom: true };
  useCanvasStore.setState({ nodes: [n] });
  for (const selected of [generated, uploaded]) {
    vi.mocked(fetch).mockResolvedValueOnce(Response.json({ id: n.id, output: versionOutput(selected, history) }));
    expect(await useCanvasStore.getState().switchNodeActiveVersion(n.id, selected.version)).toBe(true);
    const live = useCanvasStore.getState().nodes[0] as LumenMediaNode;
    expect(live.data.output?.url).toBe(selected.url);
    expect(live.data.params?.custom).toBe(true);
    expect(Boolean(live.data.params?.is_uploaded)).toBe(selected === uploaded);
    expect(isUploadedMedia(live.data)).toBe(selected === uploaded);
    expect(live.data.output?.asset_id).toBe(selected === uploaded ? 'asset' : undefined);
  }
});

it('identifies the exact toolbar target when the image comparison opens', async () => {
  const n = node('image');
  n.data.output = { active_version_id: 'v7', url: 'image7.png', versions: [2, 3, 7].map(version => ({
    version, id: 'v' + version, prompt: '', created_at: '', url: 'image' + version + '.png',
  })) };
  useCanvasStore.setState({ nodes: [n] });
  useRuntimeStore.getState().openFullscreenNode(n.id);
  await act(async () => root.render(createElement(FullscreenMediaModal)));
  const compare = [...document.querySelectorAll('button')].find(button => button.textContent?.includes('并排对比'));
  expect(compare).toBeDefined();
  await act(async () => compare!.click());
  expect(document.body.textContent).toContain('v7 (当前主版)');
  expect(document.body.textContent).toContain('下载 v7');
  expect(document.body.textContent).toContain('另存 v7 为新节点');
});

it('reverts a rejected version choice without reporting a false success', async () => {
  const n = node('image');
  n.data.output = { active_version: 2, url: 'second', versions: [
    { version: 1, prompt: 'other', created_at: 'today', url: 'first', source: 'upload' },
  ] };
  useCanvasStore.setState({ nodes: [n] });
  vi.mocked(fetch).mockResolvedValueOnce(Response.json({ detail: 'locked' }, { status: 409 }));
  expect(await useCanvasStore.getState().switchNodeActiveVersion('n', 1)).toBe(false);
  expect(useCanvasStore.getState().nodes[0].data).toEqual(n.data);
  expect(JSON.parse(String(vi.mocked(fetch).mock.calls[0][1]?.body)).expected.config.locked).toBe(false);
});

it('reviews a changed source but ignores URL signature renewal and preserves edited instructions', async () => {
  const source = (version: number, token: string) => {
    const n = node('audio');
    n.data.output = { url: 'audio.mp3?X-Tos-Signature=' + token, active_version: version, transcript: 'voice' };
    return n;
  };
  useCanvasStore.setState({ nodes: [source(1, 'first')] });
  useRuntimeStore.getState().openAudioStudio('n', 'subtitles');
  await act(async () => root.render(createElement(AudioStudioModal)));
  const editor = document.querySelector('textarea')!;
  await act(async () => type(editor, 'my edits'));
  await act(async () => useCanvasStore.setState({ nodes: [source(1, 'second')] }));
  expect(document.querySelector('[role=alertdialog]')).toBeNull();
  await act(async () => useCanvasStore.setState({ nodes: [source(2, 'second')] }));
  expect(document.querySelector('[role=alertdialog]')).toBeTruthy();
  expect(document.querySelector('[inert]')).toBeTruthy();
  await act(async () => document.querySelector<HTMLButtonElement>('[role=alertdialog] button:last-child')!.click());
  expect(editor.value).toBe('my edits');
  expect(document.querySelector('[inert]')).toBeNull();
});

it('does not let an older delayed document overwrite a newer drop on the same text node', async () => {
  const n = node('text');
  const edit = vi.fn(async () => {});
  useCanvasStore.setState({ nodes: [n], updateNodeData: edit });
  await act(async () => root.render(createElement(ReactFlowProvider, {
    initialNodes: [n],
    children: createElement(TextMediaNode as ComponentType<any>, { ...n, positionAbsoluteX: 0, positionAbsoluteY: 0 }),
  })));
  const drop = (bytes: Promise<ArrayBuffer>) => {
    const file = new File([], 'script.txt', { type: 'text/plain' });
    Object.defineProperty(file, 'arrayBuffer', { value: () => bytes });
    const event = new Event('drop', { bubbles: true, cancelable: true });
    Object.defineProperty(event, 'dataTransfer', { value: { files: [file] } });
    host.querySelector('.lumen-node-card')!.dispatchEvent(event);
  };
  let finish!: (bytes: ArrayBuffer) => void;
  const old = new Promise<ArrayBuffer>(r => { finish = r; });
  await act(async () => drop(old));
  await act(async () => drop(Promise.resolve(new TextEncoder().encode('新版').buffer)));
  await act(async () => finish(new TextEncoder().encode('过期').buffer));
  expect(edit).toHaveBeenCalledTimes(1);
  expect(edit).toHaveBeenCalledWith('n', expect.objectContaining({
    output: expect.objectContaining({ text: '新版' }),
  }), true, expect.anything());
});

it('reenables frame capture on an in-place source change and drops the old result', async () => {
  const source = (v: number) => {
    const n = node('video');
    n.data.output = { url: 'source-' + v + '.mp4', active_version: v, mime_type: 'video/mp4' };
    return n;
  };
  vi.spyOn(HTMLMediaElement.prototype, 'play').mockResolvedValue(undefined);
  vi.spyOn(HTMLMediaElement.prototype, 'pause').mockImplementation(() => {});
  let finish!: (file: File) => void;
  vi.spyOn(mediaTools, 'captureVideoFrameToFile').mockImplementation(() => new Promise(r => { finish = r; }));
  useCanvasStore.setState({ nodes: [source(1)] });
  useRuntimeStore.getState().openFullscreenNode('n', false);
  await act(async () => root.render(createElement(FullscreenMediaModal)));
  const button = () => document.querySelector<HTMLButtonElement>('button[title^="截取当前画面帧"]')!;
  await act(async () => button().click());
  expect(button().disabled).toBe(true);
  await act(async () => useCanvasStore.setState({ nodes: [source(2)] }));
  expect(button().disabled).toBe(false);
  await act(async () => finish(new File(['old'], 'frame.png')));
  expect(fetch).not.toHaveBeenCalled();
});

it('keeps grid cells pending review if node creation succeeds but the edge is refused', async () => {
  const n = node('image');
  n.data.output = { url: 'source.png', width: 900, height: 900 };
  const child = { ...node('image'), id: 'child' };
  const addNode = vi.fn(() => {
    useCanvasStore.setState({ nodes: [n, child] });
    return child.id;
  });
  const link = vi.spyOn(studioActions, 'connectDerivedProvenanceEdge').mockRejectedValue(new Error('拒绝连线'));
  useCanvasStore.setState({ nodes: [n], addNode });
  vi.spyOn(mediaTools, 'splitGridImageToFiles').mockResolvedValue([
    { file: new File(['png'], 'cell.png', { type: 'image/png' }), row: 0, col: 0, label: '#1' },
  ]);
  vi.mocked(fetch).mockResolvedValueOnce(Response.json({
    id: 'asset', url: '/cell.png', media_type: 'image', width: 300, height: 300,
  }));
  useRuntimeStore.getState().openImageStudio('n', 'split');
  await act(async () => root.render(createElement(ImageStudioModal)));
  const submit = Array.from(document.querySelectorAll('button')).find(b => b.textContent?.includes('切分为 9 个'));
  await act(async () => submit!.click());
  expect(addNode).toHaveBeenCalledTimes(1);
  expect(link).toHaveBeenCalledWith(n.id, child.id, expect.any(AbortSignal));
  expect(document.querySelector('[role=alert]')?.textContent).toContain('待核对 #1');
  expect(document.body.textContent).toContain('请核对画布上的切片');
});

it('retains previously exported cells when the source becomes locked mid-grid', async () => {
  const n = node('image');
  n.data.output = { url: 'source.png', width: 900, height: 900 };
  const child = { ...node('image'), id: 'child' };
  const addNode = vi.fn(() => child.id);
  vi.spyOn(studioActions, 'connectDerivedProvenanceEdge').mockImplementation(async () => {
    useCanvasStore.setState({
      nodes: [{ ...n, data: { ...n.data, locked: true } }, child],
      edges: [{ id: 'edge', source: n.id, target: child.id, data: { relation: 'derived' } }],
    });
  });
  useCanvasStore.setState({ nodes: [n], addNode });
  vi.spyOn(mediaTools, 'splitGridImageToFiles').mockResolvedValue(
    Array.from({ length: 9 }, (_, index) => ({
      file: new File(['png'], 'cell.png', { type: 'image/png' }),
      row: Math.floor(index / 3), col: index % 3, label: '#' + (index + 1),
    })),
  );
  vi.mocked(fetch).mockResolvedValueOnce(Response.json({
    id: 'asset', url: '/cell.png', media_type: 'image', width: 300, height: 300,
  }));
  useRuntimeStore.getState().openImageStudio('n', 'split');
  await act(async () => root.render(createElement(ImageStudioModal)));
  const submit = Array.from(document.querySelectorAll('button')).find(b => b.textContent?.includes('切分为 9 个'));
  await act(async () => submit!.click());
  expect(addNode).toHaveBeenCalledTimes(1);
  expect(fetch).toHaveBeenCalledTimes(1);
  expect(document.querySelector('[role=alert]')?.textContent).toContain('已完成 1/9');
  expect(document.body.textContent).toContain('重试 8 个失败切片');
});
