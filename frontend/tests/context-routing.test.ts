// @vitest-environment jsdom
import { act, createElement } from 'react';
import { createRoot } from 'react-dom/client';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { BottomTaskComposer } from '@/components/canvas/BottomTaskComposer';
import { FloatingWaitingApprovalCard, InlineWaitingApprovalBanner } from '@/components/chat/ApprovalCards';
import { explicitRunScope, resolveRunFocus, triggerReceptionRun } from '@/api/agentRuns';
import { bumpSessionGeneration } from '@/store/useNavigationStore';
import { useCanvasStore } from '@/store/useCanvasStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import { useChatStreamStore } from '@/store/useChatStreamStore';
import { promptForFailure } from '@/store/runtimeSubmissions';
import type { TaskBoardItem } from '@/types/canvas';

const trigger = vi.hoisted(() => vi.fn());
vi.mock('@/api', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/api')>(),
  triggerCanvasReceptionRun: trigger,
}));

const originalCanvas = useCanvasStore.getState();
const originalRuntime = useRuntimeStore.getState();
const originalChat = useChatStreamStore.getState();
const host = document.createElement('div');
let root: ReturnType<typeof createRoot>;
const submission = {
  launchId: 'launch-A', threadId: 'A', canvasId: 'c', text: '请核对定妆',
  characterIds: ['hero'], selectedNodeIds: ['node-a'], focusedNodeIds: ['node-f'],
  commentIds: ['note'], styleCardIds: ['cinema'], rawAnnotations: [{ target_node_id: 'node-a' }],
  pointAnchor: { x: 5, y: 4 }, attachments: [{ name: '衣装', node_id: 'node-b' }],
};
const response = { run_id: 'r-A', canvas_id: 'c', thread_id: 'A', status: 'running' };
const failure = { kind: 'error' as const, text: '失败', retry: { runId: 'r-A', threadId: 'A' } };
const button = (label: string) =>
  Array.from(host.querySelectorAll('button')).find((b) => b.textContent?.includes(label));
const checked = () =>
  Array.from(host.querySelectorAll('button[role="checkbox"]')).map((b) => b.getAttribute('aria-checked'));

beforeEach(() => {
  root = createRoot(host);
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new Error('offline')));
  useRuntimeStore.getState().setProviderStatus({ loaded: true, deepseekEnabled: true, arkEnabled: true });
  useCanvasStore.setState({
    activeCanvasId: 'c', activeThreadId: 'B', receptionOpen: true, canEditActiveCanvas: true,
    nodes: ['node-a', 'node-b', 'node-f'].map((id) => ({
      id, type: 'mediaNode', position: { x: 0, y: 0 },
      data: { title: id, modality: 'image', prompt: '原图', executionMode: 'agent' },
    })),
    threads: [{ id: 'A', role: 'reception_desk', title: 'A' }, { id: 'B', role: 'general', title: 'B' }],
  });
  trigger.mockReset();
});

afterEach(() => {
  act(() => root.unmount());
  useCanvasStore.setState(originalCanvas, true);
  useRuntimeStore.setState(originalRuntime, true);
  useChatStreamStore.setState(originalChat, true);
  vi.unstubAllGlobals();
});

it('uses only the failed launch, including when SSE arrives before the response', () => {
  const rt = useRuntimeStore.getState();
  rt.rememberPrompt(submission);
  rt.rememberPrompt({ ...submission, launchId: 'launch-B', threadId: 'B', text: '另一条任务' });
  rt.bindPromptRun('launch-B', { ...response, thread_id: 'B', run_id: 'r-B' });
  const resolve = () => promptForFailure(useRuntimeStore.getState().submittedPrompts, failure, 'c');
  expect(resolve()).toBeUndefined();
  rt.bindPromptRun('launch-A', response);
  rt.rememberPrompt({ ...submission, launchId: 'steer-A', text: '插话' });
  rt.bindPromptRun('steer-A', { ...response, status: 'queued' });
  expect(resolve()).toEqual({ ...submission, runId: 'r-A' });
  const list = useRuntimeStore.getState().submittedPrompts;
  expect(promptForFailure(list, failure, 'other')).toBeUndefined();
  expect(promptForFailure(list, { kind: 'error', text: '文件上传失败' }, 'c')).toBeUndefined();
  expect(promptForFailure(list, {
    ...failure, retry: { runId: 'r-A', threadId: 'B' },
  }, 'c')).toBeUndefined();
  expect(promptForFailure(list, { ...failure, retry: { launchId: 'launch-B' } }, 'c')?.text).toBe('另一条任务');
  rt.removeThreadMessages('A');
  expect(resolve()).toBeUndefined();
});

function renderComposer() {
  act(() => root.render(createElement(BottomTaskComposer, {
    onFocusNode: vi.fn(), getViewportCenter: () => ({ x: 10, y: 20 }),
  })));
}

it('keeps retry pending until provider status is confirmed and the user continues', async () => {
  const rt = useRuntimeStore.getState();
  rt.setProviderStatus({ loaded: false, deepseekEnabled: true });
  useCanvasStore.setState({ activeThreadId: 'A' });
  rt.rememberPrompt(submission);
  rt.setComposerBanner({ ...failure, retry: { launchId: submission.launchId } });
  renderComposer();
  await act(async () => button('重发')!.click());
  expect(trigger).not.toHaveBeenCalled();
  expect(useRuntimeStore.getState().settingsModalOpen).toBe(true);
  act(() => rt.setProviderStatus({ loaded: true }));
  expect(trigger).not.toHaveBeenCalled();
  trigger.mockResolvedValueOnce(response);
  await act(async () => { await rt.consumePendingByokAction()?.(); });
  expect(trigger).toHaveBeenCalledOnce();
  expect(trigger).toHaveBeenCalledWith('c', submission.text, expect.objectContaining({ threadId: 'A' }));
});

it('returns to the failed thread before resending its original references and records the new run', async () => {
  const rt = useRuntimeStore.getState();
  rt.rememberPrompt(submission);
  rt.bindPromptRun('launch-A', response);
  rt.rememberPrompt({ ...submission, launchId: 'launch-B', threadId: 'B', text: '另一条任务' });
  rt.setComposerBanner(failure);
  renderComposer();
  expect(button('重发')).toBeUndefined();
  act(() => button('回原会话')!.click());
  expect(useCanvasStore.getState().activeThreadId).toBe('A');
  expect(trigger).not.toHaveBeenCalled();
  trigger.mockResolvedValue({ ...response, run_id: 'retry-A' });
  await act(async () => button('重发')!.click());
  expect(trigger).toHaveBeenCalledWith('c', submission.text, expect.objectContaining({
    threadId: 'A', attachments: submission.attachments, characterIds: ['hero'], selectedNodeIds: ['node-a'],
    focusedNodeIds: ['node-f'], commentIds: ['note'], annotations: submission.rawAnnotations,
    pointAnchor: submission.pointAnchor, styleCardIds: ['cinema'],
  }));
  expect(useRuntimeStore.getState().submittedPrompts.at(-1)?.runId).toBe('retry-A');
});

it('prevents replay when an original selected target was removed', () => {
  const rt = useRuntimeStore.getState();
  rt.rememberPrompt(submission);
  rt.bindPromptRun('launch-A', response);
  rt.setComposerBanner(failure);
  useCanvasStore.setState({ activeThreadId: 'A' });
  renderComposer();
  expect(button('重发')).toBeDefined();
  act(() => useCanvasStore.setState((s) => ({ nodes: s.nodes.filter((n) => n.id !== 'node-a') })));
  expect(button('重发')).toBeUndefined();
  expect(host.textContent).toContain('原引用已变化');
  expect(trigger).not.toHaveBeenCalled();
});

it('does not offer a blind replay on an unrelated error or after original thread deletion', () => {
  const rt = useRuntimeStore.getState();
  rt.rememberPrompt(submission);
  rt.setComposerBanner({ kind: 'error', text: '上传失败' });
  renderComposer();
  expect(button('回原会话')).toBeUndefined();
  expect(button('重发')).toBeUndefined();
  act(() => {
    useCanvasStore.setState({ threads: [] });
    rt.setComposerBanner({ ...failure, retry: { launchId: 'launch-A' } });
  });
  expect(button('重发')).toBeUndefined();
  expect(host.textContent).toContain('无法恢复原请求');
});

const tasks: TaskBoardItem[] = ['expensive', 'dependent', 'keep'].map((id, i) => ({
  id, title: id, runId: 'approval', awaitingApproval: true, status: 'pending', progress: 0,
  modality: 'image', estimatedCny: i + 1, batchId: 1, targetNodeId: id,
  dependsOn: i === 1 ? ['expensive'] : [],
}));
function approvalCards() {
  const onApprove = vi.fn();
  const onReject = vi.fn();
  const handlers = { onApprove, onReject, approvingRunId: null, rejectingRunId: null };
  useRuntimeStore.setState({ taskBoard: tasks });
  const floating = () => act(() => root.render(createElement(FloatingWaitingApprovalCard, {
    ...handlers, approvalRunId: 'approval', approvalTitles: [], minimized: false,
    setMinimized: vi.fn(), onOpenDrawer: vi.fn(),
  })));
  const inline = () => act(() => root.render(createElement(InlineWaitingApprovalBanner, {
    ...handlers, runId: 'approval', tasks,
  })));
  return { onApprove, onReject, floating, inline };
}

it('keeps skips and recomputes dependent prices across remounts in both directions', () => {
  const { floating, inline, onApprove } = approvalCards();
  floating();
  act(() => host.querySelector<HTMLButtonElement>('button[role="checkbox"]')!.click());
  expect(checked()).toEqual(['false', 'false', 'true']);
  inline();
  expect(checked()).toEqual(['false', 'false', 'true']);
  expect(button('批准所选')?.textContent).toContain('3.00');
  act(() => button('批准所选')!.click());
  expect(onApprove).toHaveBeenCalledWith('approval', expect.objectContaining({
    approvedTaskIds: ['keep'], skippedTaskIds: ['expensive', 'dependent'],
  }));
  act(() => host.querySelectorAll<HTMLButtonElement>('button[role="checkbox"]')[2].click());
  floating();
  expect(checked()).toEqual(['false', 'false', 'false']);
  expect(button('全部跳过')).toBeDefined();
  act(() => useRuntimeStore.getState().setActiveRun('approval', 'completed', 'A'));
  expect(useRuntimeStore.getState().approvalSelections.approval).toBeUndefined();
});

it('does not transfer a skip to a later batch, and locks never become permanent skips', () => {
  const { inline, floating } = approvalCards();
  inline();
  act(() => host.querySelector<HTMLButtonElement>('button[role="checkbox"]')!.click());
  act(() => useRuntimeStore.setState({ taskBoard: tasks.map((t) => ({ ...t, batchId: 2 })) }));
  floating();
  expect(checked()).toEqual(['true', 'true', 'true']);
  const lock = (locked: boolean) => act(() => useCanvasStore.setState(s => ({
    graphMetaVersion: s.graphMetaVersion + 1,
    nodes: [{ id: 'expensive', type: 'mediaNode', position: { x: 0, y: 0 },
      data: { locked, title: '锁定', modality: 'image', prompt: '月亮', executionMode: 'agent' } }],
  })));
  lock(true);
  expect(checked()).toEqual(['false', 'false', 'true']);
  lock(false);
  expect(checked()).toEqual(['true', 'true', 'true']);
});

it('drops a superseded approval without changing the next batch', () => {
  const { floating } = approvalCards();
  floating();
  act(() => host.querySelector<HTMLButtonElement>('button[role="checkbox"]')!.click());
  expect(useRuntimeStore.getState().approvalSelections.approval.skipped.has('expensive')).toBe(true);
  act(() => useRuntimeStore.getState().updateTaskBoardItem('expensive', { supersededUnapproved: true }));
  expect(useRuntimeStore.getState().approvalSelections.approval).toBeUndefined();
});

it('does not fall back to the last submitted text after a failed retry', async () => {
  const rt = useRuntimeStore.getState();
  useCanvasStore.setState({ activeThreadId: 'A' });
  rt.rememberPrompt(submission);
  rt.setComposerBanner({ ...failure, retry: { launchId: submission.launchId } });
  renderComposer();
  trigger.mockRejectedValueOnce(new Error('模拟发送失败'));
  await act(async () => button('重发')!.click());
  act(() => rt.rememberPrompt({ ...submission, text: '另一段文字', threadId: 'B', launchId: 'unrelated' }));
  trigger.mockResolvedValueOnce({ ...response, run_id: 'retry-B' });
  await act(async () => button('重发')!.click());
  expect(trigger.mock.calls.map(call => [call[1], call[2].threadId])).toEqual([
    [submission.text, 'A'], [submission.text, 'A'],
  ]);
});

it('drops an old login’s retry before sending even if the shared canvas and thread match', async () => {
  const rt = useRuntimeStore.getState();
  useCanvasStore.setState({ activeThreadId: 'A' });
  rt.rememberPrompt(submission);
  rt.setComposerBanner({ ...failure, retry: { launchId: submission.launchId } });
  renderComposer();
  await act(async () => {
    button('重发')!.click();
    bumpSessionGeneration();
  });
  expect(trigger).not.toHaveBeenCalled();
});

it.each([true, false])('ignores a previous login’s late retry result (success=%s)', async (success) => {
  const rt = useRuntimeStore.getState();
  useCanvasStore.setState({ activeThreadId: 'A' });
  rt.rememberPrompt(submission);
  rt.setComposerBanner({ ...failure, retry: { launchId: submission.launchId } });
  renderComposer();
  trigger.mockImplementationOnce(async () => {
    bumpSessionGeneration();
    rt.setComposerBanner({ kind: 'error', text: '新账号' });
    if (!success) throw new Error('旧账号');
    return response;
  });
  await act(async () => button('重发')!.click());
  expect(trigger).toHaveBeenCalledOnce();
  expect(useRuntimeStore.getState().composerBanner).toEqual({ kind: 'error', text: '新账号' });
  expect(useRuntimeStore.getState().submittedPrompts.every((s) => !s.runId)).toBe(true);
});

it('does not dispatch an old launch after awaiting MCP settings', async () => {
  const pending = triggerReceptionRun('c', '旧请求');
  bumpSessionGeneration();
  await expect(pending).rejects.toThrow('登录状态已变更');
  expect(fetch).not.toHaveBeenCalled();
});

it('only sends the explicitly reviewed targets even if an excluded node is still selected', async () => {
  useCanvasStore.setState({
    nodes: [{ id: 'excluded', selected: true, type: 'mediaNode', position: { x: 0, y: 0 },
      data: { title: 'Excluded', modality: 'image', prompt: '', executionMode: 'agent' } }],
  });
  expect(resolveRunFocus(['reviewed'])).toEqual(['excluded']);
  const scope = explicitRunScope(['reviewed']);
  const request = vi.mocked(fetch);
  request.mockResolvedValueOnce(Response.json({ run_id: 'review', status: 'queued' }));
  await triggerReceptionRun('c', '圈画说明', { ...scope, annotations: [{ note: '保持画幅' }] });
  const body = JSON.parse(String(request.mock.calls.at(-1)?.[1]?.body));
  expect(body.selected_node_ids).toEqual(['reviewed']);
  expect(body).not.toHaveProperty('focused_node_ids');
  expect(scope.focusedNodeIds).toEqual([]);
});

it('keeps the original surrounding focus for annotation and comment retries', () => {
  const select = (...ids: string[]) => useCanvasStore.setState({
    nodes: ids.map(id => ({ id, selected: true, type: 'mediaNode', position: { x: 0, y: 0 },
      data: { title: id, modality: 'image', prompt: '', executionMode: 'agent' } })),
  });
  select('bound', 'original');
  const focused = resolveRunFocus(['bound']);
  expect(focused).toEqual(['original']);
  select('other');
  expect(resolveRunFocus(['bound'], focused)).toEqual(['original']);
  expect(resolveRunFocus(['bound'], [])).toEqual([]);
});

it.each([false, true])('replays a historical pair without attaching ambient images or adopting a new selection (%j)', async (attached: boolean) => {
  const selected = attached ? ['left'] : [];
  const request = vi.mocked(fetch);
  request.mockResolvedValueOnce(Response.json({ run_id: 'replay', status: 'queued' }));
  await triggerReceptionRun('c', '只改右图', {
    selectedNodeIds: selected, focusedNodeIds: [],
    turnBinding: { image_order: ['left', 'right'], image_versions: {}, literal_character_ids: [] },
  });
  const body = JSON.parse(String(request.mock.calls.at(-1)?.[1]?.body));
  expect(body.selected_node_ids).toEqual(selected);
  expect(body.focused_node_ids).toEqual(attached ? ['right'] : ['left', 'right']);
});
