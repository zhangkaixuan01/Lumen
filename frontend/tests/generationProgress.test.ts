// @vitest-environment jsdom
import { act, createElement } from 'react';
import { createRoot } from 'react-dom/client';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { TaskBoardPanel } from '@/components/chat/TaskProgressPanel';
import { useNodeApprovalState } from '@/components/canvas/nodes/shared/NodeStatusBadges';
import { elapsedSeconds } from '@/lib/taskProgress';
import { clearGenerationTimings, markGeneration, markImageInView, markPreviewInView } from '@/lib/generationTiming';
import { useCanvasStore } from '@/store/useCanvasStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import type { TaskBoardItem } from '@/types/canvas';

const start = '2026-12-27T12:04:53.662+08:00';
const task: TaskBoardItem = {
  id: 'task', runId: 'r', title: '潮汐·推近', modality: 'video', targetNodeId: 'n',
  status: 'running', progress: 31, startedAt: start,
};
const panel = (current: TaskBoardItem, select = vi.fn()) => createElement(TaskBoardPanel, {
  tasks: [current], title: '生成任务', threadRunId: 'r', threadRunStatus: 'running',
  isRunBusy: true, approvingRunId: null, rejectingRunId: null, onSelectTask: select,
  onStopRun: vi.fn(), onApproveRun: vi.fn(), onRejectRun: vi.fn(),
});
let target: HTMLDivElement;
let root: ReturnType<typeof createRoot>;
beforeEach(() => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  vi.useFakeTimers();
  vi.setSystemTime(Date.parse('2026-12-27T12:05:04.975+08:00'));
  useRuntimeStore.setState({ nodeRuntime: {}, fullscreenNodeId: null });
  target = document.createElement('div');
  root = createRoot(target);
});

afterEach(() => {
  act(() => root.unmount());
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

it('recovers the actual elapsed seconds on first paint and on wake without counting timer ticks', () => {
  act(() => root.render(panel(task)));
  expect(target.textContent).toContain('00:11');
  act(() => {
    vi.setSystemTime(Date.parse('2026-12-27T12:05:27.483+08:00'));
    document.dispatchEvent(new Event('visibilitychange'));
  });
  expect(target.textContent).toContain('00:33');
  act(() => root.render(panel({ ...task, status: 'ready', startedAt: undefined })));
  expect(target.textContent).not.toContain('00:');
  expect(target.textContent).toContain('排队中');
  expect(elapsedSeconds(Date.now(), 'invalid')).toBeNull();
  expect(elapsedSeconds(Date.now(), new Date(Date.now() + 5000).toISOString())).toBeNull();
});

it('opens usable media before the summary without changing the selected card or revealing an old version', () => {
  const select = vi.fn();
  useCanvasStore.setState({ nodes: [{
    id: 'n', type: 'mediaNode', position: { x: 0, y: 0 },
    data: { modality: 'video', title: task.title, prompt: '', executionMode: 'agent', output: { url: 'sample.mp4' } },
  }] });
  act(() => root.render(panel({ ...task, status: 'completed', progress: 100 }, select)));
  expect(target.querySelector('button[aria-label^="预览"]')).toBeNull();
  act(() => useRuntimeStore.getState().setNodeRuntime('n', { status: 'done', progress: 100 }));
  const preview = target.querySelector<HTMLButtonElement>('button[aria-label^="预览"]');
  expect(preview).not.toBeNull();
  expect(target.textContent).toContain('正在整理结果');
  act(() => preview!.click());
  expect(useRuntimeStore.getState().fullscreenNodeId).toBe('n');
  expect(select).not.toHaveBeenCalled();
});

it('bounds local marks, checks the delivered version and clears on a canvas change', () => {
  const keys: string[] = [];
  vi.stubGlobal('performance', {
    now: () => 10,
    getEntriesByName: (name: string) => keys.filter(key => key === name),
    mark: (name: string) => keys.push(name),
    clearMarks: (name: string) => {
      for (let i = keys.length - 1; i >= 0; i--) if (keys[i] === name) keys.splice(i, 1);
    },
  });
  const frames: FrameRequestCallback[] = [];
  vi.stubGlobal('requestAnimationFrame', (callback: FrameRequestCallback) => frames.push(callback));
  const image = {
    isConnected: true, complete: true, naturalWidth: 480,
    getBoundingClientRect: () => ({ top: 10, left: 10, right: 490, bottom: 490 }),
  } as HTMLImageElement;
  for (let i = 0; i < 64; i++) markGeneration('reply', 'r');
  expect(keys.length).toBeLessThanOrEqual(32);
  markGeneration('output', 'r', 'n', 2);
  markImageInView('n', 1, image);
  expect(frames.length).toBe(0);
  markImageInView('n', 2, image);
  markImageInView('n', 2, image);
  frames.splice(0).forEach(f => f(10));
  expect(keys.filter(x => x === 'lumen:image-in-view')).toHaveLength(1);
  for (const stage of ['poster-in-view', 'audio-controls-in-view'] as const) {
    markGeneration('output', 'r', 'n', 2);
    markPreviewInView('n', 2, image, stage);
    frames.splice(0).forEach(f => f(20));
    expect(keys.filter(x => x === 'lumen:' + stage)).toHaveLength(1);
  }
  markGeneration('output', 'r', 'n', 3);
  markImageInView('n', 3, image);
  clearGenerationTimings();
  frames.splice(0).forEach(f => f(20));
  expect(keys).toEqual([]);
});

it('keeps unknown progress indeterminate, including when the node had another attempt', () => {
  useRuntimeStore.setState({ nodeRuntime: { n: {
    status: 'generating', progress: 15, startedAt: '2026-12-27T12:00:00.000+08:00', stage: '上一轮处理中',
  } } });
  act(() => root.render(panel({ ...task, status: 'ready', progress: 5, startedAt: undefined })));
  expect(target.textContent).toContain('排队中');
  expect(target.textContent).not.toMatch(/%|上一轮|排队较久|切引擎|05:04/);
  act(() => root.render(panel({ ...task, progress: 0, stage: '等待供应商' })));
  expect(target.textContent).toContain('等待供应商');
  expect(target.textContent).toContain('00:11');
  expect(target.textContent).not.toContain('%');
  act(() => root.render(panel({ ...task, progress: 6 })));
  expect(target.textContent).toContain('6%');
  expect(target.textContent).not.toContain('排队中');
  act(() => root.render(panel({ ...task, status: 'cancelled' })));
  expect(target.textContent).toContain('取消 1');
  expect(target.textContent).not.toMatch(/0\s*\/\s*1/);
});

it('distinguishes upload, queue and measured node progress', () => {
  function Probe() {
    const { busyLabel, progress } = useNodeApprovalState('n', false);
    return busyLabel + ' ' + progress;
  }
  act(() => root.render(createElement(Probe)));
  const update = useRuntimeStore.getState().setNodeRuntime;
  act(() => update('n', { status: 'queued', progress: 5 }));
  expect(target.textContent).toBe('排队中 0');
  act(() => update('n', { status: 'generating', stage: '上传中', progress: 0 }));
  expect(target.textContent).toBe('上传中 0');
  act(() => update('n', { status: 'generating', stage: '渲染', progress: 6 }));
  expect(target.textContent).toBe('生成中 6');
});
