// @vitest-environment jsdom
import { act, createElement } from 'react';
import { createRoot } from 'react-dom/client';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { AgentViewportNavigation } from '@/components/canvas/AgentViewportNavigation';
import { useCanvasStore } from '@/store/useCanvasStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import { getLastCanvasInteractionAt, getViewportIntentRevision, markCanvasInteraction, runtimeBag } from '@/store/runtimeSession';

const flow = vi.hoisted(() => ({ fitView: vi.fn(), getViewport: vi.fn(), setViewport: vi.fn() }));
vi.mock('@xyflow/react', async original => ({
  ...await original<typeof import('@xyflow/react')>(), useReactFlow: () => flow,
}));

const target = { nodeIds: ['n'], threadId: 'thread', runId: 'current', ts: 1 };
const initial = { x: 10, y: 20, zoom: 0.4 };
let root: ReturnType<typeof createRoot>;
let stage: HTMLElement;
const canvas = useCanvasStore.getState();
const runtime = useRuntimeStore.getState();

beforeEach(() => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  vi.useFakeTimers();
  vi.spyOn(document, 'hasFocus').mockReturnValue(true);
  vi.stubGlobal('matchMedia', () => ({ matches: true }));
  runtimeBag.lastCanvasInteractionAt = 0;
  flow.getViewport.mockReturnValue(initial);
  useCanvasStore.setState({
    activeThreadId: 'thread', receptionOpen: true,
    nodes: [{ type: 'mediaNode', id: 'n', position: { x: 1, y: 2 },
      data: { title: 'one', modality: 'image', prompt: '', executionMode: 'manual' } }],
  });
  useRuntimeStore.setState({
    canvasToolMode: 'select', activeRunsByThread: { thread: { runId: 'current', status: 'running' } },
  });
  stage = document.body.appendChild(document.createElement('main'));
  root = createRoot(stage);
  act(() => root.render(createElement(AgentViewportNavigation, { stageRef: { current: stage }, maxZoom: 0.82 })));
});

afterEach(() => {
  act(() => root.unmount());
  stage.remove();
  useRuntimeStore.setState(runtime, true);
  useCanvasStore.setState(canvas, true);
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  vi.clearAllMocks();
});

function request(agent: 'auto' | 'requested') {
  act(() => runtime.requestViewportFocus({ ...target, agent }));
  act(() => { vi.advanceTimersToNextFrame(); });
}
function finish() {
  act(() => { vi.advanceTimersByTime(50); });
}

it('drops a queued jump if the run ends between delivery and animation', () => {
  request('auto');
  act(() => useRuntimeStore.setState({ activeRunsByThread: {} }));
  finish();
  expect(flow.fitView).not.toHaveBeenCalled();
  expect(useRuntimeStore.getState().viewportFocusRequest).toBeNull();
  expect(stage.textContent).toBe('');
});

it('checks for a new editor at the point of movement and offers a suggestion instead', () => {
  request('auto');
  act(() => useRuntimeStore.setState({ localEditingNodeId: 'n' }));
  finish();
  expect(flow.fitView).not.toHaveBeenCalled();
  expect(useRuntimeStore.getState().viewportSuggestion?.nodeIds).toEqual(['n']);
});

it('keeps the original return point across requests, pauses following and clears it on thread switch', () => {
  runtime.setFollowingUserId('peer');
  request('requested');
  finish();
  expect(flow.fitView).toHaveBeenCalledWith(expect.objectContaining({ duration: 0, maxZoom: 0.82 }));
  expect(useRuntimeStore.getState().followPaused).toBe(true);
  flow.getViewport.mockReturnValue({ x: 12, y: 80, zoom: 0.8 });
  request('requested');
  finish();
  act(() => stage.querySelector('button')!.click());
  expect(flow.setViewport).toHaveBeenCalledWith(initial, { duration: 0 });
  request('requested');
  finish();
  act(() => useCanvasStore.setState({ activeThreadId: 'different' }));
  expect(stage.textContent).toBe('');
});

it('maintains a live follow on a background request, then pauses for a manual local jump', () => {
  act(() => runtime.setFollowingUserId('peer'));
  request('auto');
  finish();
  expect(flow.fitView).not.toHaveBeenCalled();
  expect(useRuntimeStore.getState().followPaused).toBe(false);
  expect(useRuntimeStore.getState().viewportSuggestion?.nodeIds).toEqual(['n']);
  act(() => runtime.requestViewportFocus({ nodeIds: ['n'], ts: 3 }));
  finish();
  expect(flow.fitView).toHaveBeenCalledOnce();
  expect(useRuntimeStore.getState().followPaused).toBe(true);
  act(() => runtime.setFollowingUserId('peer'));
  expect(useRuntimeStore.getState().followPaused).toBe(false);
});

it('bounds long-distance zoom on virtualized canvases while retaining motion preferences', () => {
  vi.stubGlobal('matchMedia', () => ({ matches: false }));
  const first = useCanvasStore.getState().nodes[0];
  useCanvasStore.setState({
    nodes: [first, ...Array.from({ length: 70 }, (_, i) => ({ ...first, id: 'other' + i }))],
  });
  request('requested');
  finish();
  expect(flow.fitView).toHaveBeenCalledWith(expect.objectContaining({ interpolate: 'linear', duration: 420 }));
  act(() => useCanvasStore.setState({ nodes: [first] }));
  request('requested');
  finish();
  expect(flow.fitView).toHaveBeenLastCalledWith(expect.objectContaining({ interpolate: 'smooth' }));
});

it('keyboard selection defers automatic Agent focus without cancelling first fit, even in the same millisecond', () => {
  const start = getViewportIntentRevision();
  markCanvasInteraction('selection');
  expect(getLastCanvasInteractionAt()).toBe(Date.now());
  expect(getViewportIntentRevision()).toBe(start);
  markCanvasInteraction();
  expect(getViewportIntentRevision()).toBe(start + 1);
});
