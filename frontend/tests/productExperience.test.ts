// @vitest-environment jsdom
import { act, createElement } from 'react';
import { createRoot } from 'react-dom/client';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { InlineWaitingApprovalBanner, FloatingWaitingApprovalCard } from '@/components/chat/ApprovalCards';
import { ChatMessageCard, type ChatMessageCardProps } from '@/components/chat/ChatMessageCard';
import { recordFailedReply } from '@/store/runtimeMessageActions';
import { hasAcceptedRetry } from '@/store/runtimeSubmissions';
import { recordStopReceipt } from '@/store/stopReceipt';
import { RunStatusAnnouncement } from '@/components/chat/RunStatusAnnouncement';
import { RunUndoAction } from '@/components/chat/RunUndoAction';
import { useRunRevert } from '@/components/chat/useRunRevert';
import { parseAgentStep, parseChangesetSummary } from '@/store/runtimePayloads';
import { CreativeSpecsCard } from '@/components/chat/CreativeSpecsCard';
import { historicalStepSummary } from '@/components/chat/chatHelpers';
import { agentErrorText, groupRetryHistory } from '@/lib/agentFeedback';
import { captureApprovalGuard } from '@/components/chat/useApprovalSelection';
import { persistComposer } from '@/store/composerDrafts';
import { draftKey, saveDraft, readDraft, clearTabDrafts, getHomeFiles, remainingAttachmentNames, setHomeFiles } from '@/store/tabDrafts';
import { useCanvasStore } from '@/store/useCanvasStore';
import { useAuthStore } from '@/store/useAuthStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import type { ReceptionMessage, TaskBoardItem } from '@/types/canvas';

const cs = useCanvasStore.getState();
const rt = useRuntimeStore.getState();
const auth = useAuthStore.getState();
const host = document.createElement('div');
const model = 'volcengine:doubao-seedream-5-5-261028';
const tasks: TaskBoardItem[] = ['blue','warm'].map((id) => ({
  id, runId: 'r', targetNodeId: id, batchId: 1, title: id, estimatedCny: 0.35, status: 'pending',
  awaitingApproval: true, modality: 'image', modelSpec: model, params: { size: '4K', resolution: '4K' }, progress: 0,
}));
const handlers = { onApprove: vi.fn(), onReject: vi.fn(), approvingRunId: null, rejectingRunId: null };
let root: ReturnType<typeof createRoot>;
const byText = (label: string) => Array.from(host.querySelectorAll('button')).find((b) => b.textContent?.includes(label))!;
const boxes = () => Array.from(host.querySelectorAll<HTMLButtonElement>('button[role="checkbox"]'));
const checked = () => boxes().map((b) => b.getAttribute('aria-checked'));
const render = (list = tasks) => act(() => root.render(createElement(InlineWaitingApprovalBanner, {
  runId: 'r', tasks: list, ...handlers,
})));
const reload = (list = tasks) => {
  act(() => root.render(null));
  useRuntimeStore.setState({ approvalSelections: {}, taskBoard: list.map((t) => ({ ...t, restoredApproval: true })) });
  act(() => root.render(createElement(FloatingWaitingApprovalCard, {
    approvalRunId: 'r', approvalTitles: [], minimized: false, setMinimized: vi.fn(), onOpenDrawer: vi.fn(), ...handlers,
  })));
};

beforeEach(() => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new Error('offline')));
  vi.clearAllMocks();
  root = createRoot(host);
  useAuthStore.setState({ user: { id: 'u' } as NonNullable<typeof auth.user> });
  useCanvasStore.setState({ activeCanvasId: 'c', canEditActiveCanvas: true, activeThreadId: 'a',
    threads: [{ id: 'a', title: 'A', role: 'reception_desk' }, { id: 'b', title: 'B', role: 'general' }],
    nodes: tasks.map((t) => ({ id: t.id, type: 'mediaNode', position: { x: 0, y: 0 },
      data: { title: t.id, prompt: 'prompt', executionMode: 'agent', modality: 'image', model, params: t.params } })),
    updateNodeData: async (id, patch) => useCanvasStore.setState((s) => ({
      graphMetaVersion: s.graphMetaVersion + 1,
      nodes: s.nodes.map((n) => n.id !== id ? n : { ...n, data: { ...n.data, ...patch } }),
    })),
  });
  useRuntimeStore.setState({ taskBoard: tasks, providerStatus: { ...rt.providerStatus, loaded: true, arkEnabled: true } });
});
afterEach(() => {
  act(() => root.unmount());
  clearTabDrafts();
  useAuthStore.setState(auth, true);
  useRuntimeStore.setState(rt, true);
  useCanvasStore.setState(cs, true);
  vi.unstubAllGlobals();
});

it.each([0, 1])('keeps positive approval choices across hard reload, excluded index %i', (excluded) => {
  render();
  act(() => boxes()[excluded].click());
  reload();
  expect(checked()).toEqual(excluded === 0 ? ['false', 'true'] : ['true', 'false']);
  act(() => byText('批准可用').click());
  const chosen = tasks[1 - excluded].id;
  expect(handlers.onApprove).toHaveBeenCalledWith('r', expect.objectContaining({
    approvedTaskIds: [chosen], skippedTaskIds: [tasks[excluded].id],
    reviewedTasks: { [chosen]: expect.objectContaining({ target_node_id: chosen, estimated_cny: 0.35 }) },
  }));
});

it('shows why locked and dependent tasks are skipped, while keeping their prices readable', async () => {
  await act(() => useCanvasStore.getState().updateNodeData('blue', { locked: true }));
  render([tasks[0], { ...tasks[1], dependsOn: ['blue'] }]);
  expect(checked()).toEqual(['false', 'false']);
  expect(boxes().every(box => box.disabled)).toBe(true);
  const rows = host.querySelectorAll('.lm-approval-item');
  for (const [index, reason] of ['已锁定，无法生成', '随上游一并跳过'].entries()) {
    expect(rows[index].querySelector('.lm-approval-spec')?.textContent).toContain(reason);
    expect(rows[index].querySelector('.sr-only')?.textContent).toContain(reason);
    expect(rows[index].textContent).toContain('¥0.35');
  }
  expect(byText('请选择任务').disabled).toBe(true);
  expect(handlers.onApprove).not.toHaveBeenCalled();
});

it('does not quote a skipped task or show a partial price as the selected total', () => {
  render([tasks[0], { ...tasks[1], estimatedCny: 0 }]);
  expect(checked()).toEqual(['true', 'true']);
  expect(host.textContent).toContain('已估价部分 ¥0.35');
  expect(host.textContent).toContain('所选费用待核对');
  expect(byText('批准所选').textContent).not.toContain('¥');
  act(() => boxes()[0].click());
  expect(byText('批准所选').textContent).not.toContain('¥');
  expect(host.textContent).not.toContain('本次所选预计 ¥0.00');
  act(() => boxes()[0].click());
  act(() => boxes()[1].click());
  expect(byText('批准所选').textContent).toContain('¥0.35');
  expect(host.textContent).not.toContain('所选费用待核对');
});

it('does not present partial costs as complete quotes in warnings or tier previews', () => {
  const mixed = [{ ...tasks[0], estimatedCny: 125.25 }, { ...tasks[1], estimatedCny: 0 }];
  render(mixed);
  for (const floating of [false, true]) {
    if (floating) reload(mixed);
    expect(checked()).toEqual(['true', 'true']);
    expect(host.textContent).toContain('已估价部分 ¥125.25');
    expect(host.textContent).toContain('请核对时长与分辨率后确认');
    expect(host.textContent).not.toMatch(/高消耗任务提醒（[^）]+） · 约 ¥125\.25/);
    const tier = byText('调整所选 2 项为 Flash');
    expect(tier.textContent).not.toContain('省');
    act(() => tier.click());
    expect(host.textContent).toContain('应用调整');
    expect(host.textContent).not.toContain('本批预估 ¥');
    expect(host.textContent).not.toContain('¥0.00 →');
    expect(handlers.onApprove).not.toHaveBeenCalled();
  }
});

it('keeps the high-cost warning visible outside the details when selecting an expensive task', () => {
  render([tasks[0], { ...tasks[1], estimatedCny: 125.25 }]);
  expect(host.textContent).toContain('请核对时长与分辨率后确认');
  expect(host.querySelector('details')?.textContent ?? '').not.toContain('请核对时长与分辨率后确认');
  act(() => boxes()[1].click());
  expect(host.textContent).not.toContain('请核对时长与分辨率后确认');
  expect(host.querySelector('details')?.textContent).toContain('跳过项估价（未计入） ¥125.25');
  expect(byText('批准所选').textContent).toContain('¥0.35');
});

it.each([true, false])('opens setup for missing model credentials without approving (current model: %s)', current => {
  useRuntimeStore.setState({ providerStatus: { ...rt.providerStatus, loaded: true, arkEnabled: false } });
  render();
  const before = useCanvasStore.getState().nodes;
  const selection = checked();
  act(() => host.querySelector<HTMLButtonElement>('button[aria-label="模型与参数设置"]')!.click());
  const configure = Array.from(host.querySelectorAll('button')).find(button =>
    button.textContent?.includes('前往配置') && (button.getAttribute('aria-current') === 'true') === current,
  )!;
  expect(configure).toBeDefined();
  expect(configure.disabled).toBe(false);
  expect(configure.getAttribute('aria-haspopup')).toBe('dialog');
  expect(configure.hasAttribute('aria-disabled')).toBe(false);
  act(() => configure.click());
  expect(useRuntimeStore.getState().settingsSection).toBe('providers');
  expect(useRuntimeStore.getState().settingsModalOpen).toBe(true);
  expect(useCanvasStore.getState().nodes).toBe(before);
  expect(checked()).toEqual(selection);
  expect(handlers.onApprove).not.toHaveBeenCalled();
});

it('requires choices for missing records, new items, changed prices and new principals', () => {
  reload();
  expect(checked()).toEqual(['false', 'false']);
  expect(byText('请选择任务').disabled).toBe(true);
  act(() => byText('请选择任务').click());
  expect(handlers.onReject).not.toHaveBeenCalled();
  expect(handlers.onApprove).not.toHaveBeenCalled();
  act(() => boxes()[1].click());
  reload([...tasks, { ...tasks[0], id: 'extra' }]);
  expect(checked()).toEqual(['false', 'true', 'false']);
  reload(tasks.map((t) => ({ ...t, estimatedCny: 8 })));
  expect(host.textContent).toMatch(/¥0\.35.*→.*¥8/);
  expect(checked()).toEqual(['false', 'false']);
  expect(byText('请选择任务').disabled).toBe(true);
  act(() => byText('请选择任务').click());
  expect(handlers.onReject).not.toHaveBeenCalled();
  expect(handlers.onApprove).not.toHaveBeenCalled();
  act(() => boxes()[1].click());
  act(() => root.render(null));
  useAuthStore.setState({ user: { id: 'other' } as NonNullable<typeof auth.user> });
  reload();
  expect(checked()).toEqual(['false', 'false']);
  reload([]);
  expect(byText('等待同步清单')?.disabled).toBe(true);
  expect(byText('全部跳过')?.disabled).toBe(true);
});

it('omits empty tier changes for models with a single tier in both approval views', async () => {
  const fixed = 'dashscope:wan2.7-image-pro';
  await act(() => useCanvasStore.getState().updateNodeData('blue', { model: fixed }));
  const list = [{ ...tasks[0], modelSpec: fixed }];
  render(list);
  expect(checked()).toEqual(['true']);
  expect(byText('调整所选')).toBeUndefined();
  reload(list);
  expect(checked()).toEqual(['true']);
  expect(byText('调整所选')).toBeUndefined();
});

it('previews the exact affected tier and restores original resolution without changing the other item', () => {
  render();
  act(() => boxes()[1].click());
  act(() => byText('调整所选 1 项为 Flash').click());
  expect(host.textContent).toMatch(/4K.*→.*2K/);
  expect(useCanvasStore.getState().nodes[0].data.model).toBe(model);
  act(() => byText('应用调整').click());
  expect(checked()).toEqual(['false', 'false']);
  const changed = useCanvasStore.getState().nodes;
  expect(changed[0].data.params).toMatchObject({ resolution: '2K' });
  expect(changed[1].data.model).toBe(model);
  expect(changed[1].data.params).toMatchObject({ resolution: '4K' });
  act(() => byText('撤销本次批量调整').click());
  expect(useCanvasStore.getState().nodes[0].data.params).toMatchObject({ resolution: '4K' });
  expect(useCanvasStore.getState().nodes[0].data.model).toBe(model);
  act(() => boxes()[0].click());
  act(() => byText('批准所选').click());
  expect(handlers.onApprove).toHaveBeenCalledWith('r', expect.objectContaining({
    approvedTaskIds: ['blue'], skippedTaskIds: ['warm'],
    taskModels: { blue: model }, taskParams: { blue: expect.objectContaining({ resolution: '4K' }) },
  }));
});

it.each([[false,true],[true,false],[true,true]])('only writes canvas defaults with optedIn=%s sent=%s', async (optedIn, sent) => {
  const save = vi.fn();
  useCanvasStore.setState({ updateCanvasSettings: save, canvasSettings: { production_bible: { default_ratio: '16:9' } } });
  act(() => root.render(createElement(CreativeSpecsCard, {
    action: { action: 'ask_specs', label: '创作规格', questions: [{ id: 'ratio', header: '画幅', options: [{ label: '1:1（推荐）' }] }] },
    isLastMessage: true, isRunBusy: false, onSendPrompt: async () => sent,
  })));
  if (optedIn) act(() => host.querySelector<HTMLInputElement>('input[type=checkbox]')!.click());
  await act(async () => byText('确认并继续').click());
  expect(save).toHaveBeenCalledTimes(optedIn && sent ? 1 : 0);
  if (optedIn && sent) expect(save.mock.calls[0][0].production_bible.default_ratio).toBe('1:1');
});

it('isolates composer drafts and rejects removed references and revoked canvases', () => {
  const stop = useRuntimeStore.subscribe(persistComposer);
  try {
    rt.syncComposerActiveThread('a');
    rt.setComposerDraft('first');
    rt.setComposerRefNodes(['blue','removed']);
    rt.syncComposerActiveThread('b');
    expect(useRuntimeStore.getState().composerDraft).toBe('');
    rt.setComposerDraft('second');
    rt.resetRuntime();
    rt.syncComposerActiveThread('a');
    expect(useRuntimeStore.getState().composerDraft).toBe('first');
    expect(useRuntimeStore.getState().composerRefNodeIds).toEqual(['blue']);
    rt.clearComposerDraftForThread('a');
    expect(readDraft(draftKey('composer','c','a'))).toBeNull();
    clearTabDrafts('c');
    expect(readDraft(draftKey('composer','c','b'))).toBeNull();
  } finally { stop(); }
});

it('rechecks live references when switching back to a thread without a reload', () => {
  rt.syncComposerActiveThread('a');
  rt.setComposerDraft('keep text');
  rt.setComposerRefNodes(['blue', 'warm']);
  rt.syncComposerActiveThread('b');
  useCanvasStore.setState((s) => ({ nodes: s.nodes.filter((n) => n.id !== 'blue') }));
  rt.syncComposerActiveThread('a');
  expect(useRuntimeStore.getState().composerDraft).toBe('keep text');
  expect(useRuntimeStore.getState().composerRefNodeIds).toEqual(['warm']);
});

it('keeps every missing attachment when only part of a draft was reattached', () => {
  const saved = ['blue.jpg', 'blue.jpg', 'warm.mp3'];
  const restored = [new File(['one'], 'blue.jpg'), new File(['other'], 'unrelated.jpg')];
  expect(remainingAttachmentNames(saved, restored)).toEqual(['blue.jpg', 'warm.mp3']);
  expect(saved).toHaveLength(3);
});

it('expires tab drafts, handles corrupt storage, and keeps actual files out of the serialized draft', () => {
  const key = draftKey('home');
  setHomeFiles(key, [new File(['private'], 'test.jpg')]);
  saveDraft(key, { prompt: 'try it' });
  expect(sessionStorage.getItem(key)).not.toContain('private');
  expect(getHomeFiles(key)).toHaveLength(1);
  sessionStorage.setItem(key, JSON.stringify({ at: Date.now() - 13 * 3600000, value: 'old' }));
  expect(readDraft(key)).toBeNull();
  expect(getHomeFiles(key)).toHaveLength(0);
  sessionStorage.setItem(key, '{');
  expect(readDraft(key)).toBeNull();
  clearTabDrafts();
  expect(getHomeFiles(key)).toEqual([]);
});

it('preserves partial outcomes when only the terminal event arrives, including duplicate delivery', () => {
  const data = { message_id: 'err1', error: 'timeout', generation_outcomes: { completed: 1, failed: 1 },
    changeset_summary: { created: 1 } };
  recordFailedReply(useRuntimeStore.getState(), 'a', 'failed', { data }, false);
  recordFailedReply(useRuntimeStore.getState(), 'a', 'failed', { data: { error: 'timeout' } }, false);
  const replies = useRuntimeStore.getState().messagesByThread.a.filter((m) => m.id === 'err1');
  expect(replies).toHaveLength(1);
  expect(replies[0].generationOutcomes?.completed).toBe(1);
  expect(replies[0].changesetSummary?.total).toBe(1);
});

it('matches retries to the failed attempt, never to equal text or an unrelated banner', () => {
  const user: ReceptionMessage = { id: 'q', role: 'user', content: '一张封面', createdAt: '' };
  const error: ReceptionMessage = { id: 'e', role: 'assistant', isError: true, runId: 'one',
    content: 'status_code: 400 body: private', createdAt: '' };
  const repeat = { ...user, id: 'q2' };
  expect(groupRetryHistory([user,error,repeat])).toHaveLength(3);
  const grouped = groupRetryHistory([user,error,{ ...repeat, retryOf: 'one' }]);
  expect(grouped).toHaveLength(1);
  expect(grouped[0].retryHistory?.[0]).toContain('检查输入');
  expect(JSON.stringify(grouped)).not.toContain('private');
  rt.rememberPrompt({ canvasId: 'c', threadId: 'a', text: user.content, launchId: 'retry', retryOf: 'one' });
  expect(hasAcceptedRetry(useRuntimeStore.getState(), 'a', 'one')).toBe(false);
  for (const runId of ['other', 'one']) {
    rt.setComposerBanner({ kind: 'error', text: 'failed', retry: { threadId: 'a', runId } });
    rt.bindPromptRun('retry', { run_id: 'two', canvas_id: 'c', thread_id: 'a', status: 'running' });
    expect(Boolean(useRuntimeStore.getState().composerBanner)).toBe(runId === 'other');
    expect(hasAcceptedRetry(useRuntimeStore.getState(), 'a', 'one')).toBe(true);
    expect(hasAcceptedRetry(useRuntimeStore.getState(), 'b', 'one')).toBe(false);
  }
});

it('turns completed approval requests into history and avoids leaking provider diagnostics', () => {
  expect(historicalStepSummary('生成前确认：等待确认 1 项生成')).toContain('曾请求确认 1 项生成');
  expect(historicalStepSummary('等待确认外部写入')).toBe('等待确认外部写入');
  for (const [code, label] of [['401','未授权'],['429','额度'],['504','超时'],['400','参数']]) {
    const text = agentErrorText('model_name: test body: private',code);
    expect(text).toContain(label);
    expect(text).not.toContain('private');
  }
});

it.each([true, false])('allows explicit settings undo only for the unchanged saved version (conflict=%s)', async (conflict) => {
  const save = vi.fn(async (settings, options) => {
    const effective = { visual_style: '', negative_constraints: '', audio_pacing: '', ...settings.production_bible };
    useCanvasStore.setState({ canvasSettings: { production_bible: effective } });
    options?.onApplied?.({ default_ratio: '16:9' }, effective);
    return true;
  });
  useCanvasStore.setState({ updateCanvasSettings: save, canvasSettings: { production_bible: { default_ratio: '16:9' } } });
  act(() => root.render(createElement(CreativeSpecsCard, {
    action: { action: 'ask_specs', label: '创作规格', questions: [{ id: 'ratio', header: '画幅', options: [{ label: '1:1（推荐）' }] }] },
    isLastMessage: true, isRunBusy: false, onSendPrompt: async () => true,
  })));
  act(() => host.querySelector<HTMLInputElement>('input[type=checkbox]')!.click());
  await act(async () => byText('确认并继续').click());
  expect(useCanvasStore.getState().canvasSettings.production_bible?.default_ratio).toBe('1:1');
  if (conflict) act(() => {
    useCanvasStore.setState({ canvasSettings: { production_bible: { default_ratio: '9:16' } } });
  });
  await act(async () => byText('撤销默认值更改').click());
  expect(save).toHaveBeenCalledTimes(conflict ? 1 : 2);
  expect(useCanvasStore.getState().canvasSettings.production_bible?.default_ratio).toBe(conflict ? '9:16' : '16:9');
});

it('sends a guarded defaults patch and restores local settings without copying inherited values', async () => {
  const project = { default_ratio: '16:9', visual_style: '海边', updated_at: '2026-01-01' };
  const saved = { ...project, default_ratio: '1:1', audio_pacing: '', updated_at: '2026-02-01' };
  const fetchSettings = vi.fn()
    .mockResolvedValueOnce({ ok: true, json: async () => ({
      settings: { production_bible: saved }, previous_production_bible: {},
    }) })
    .mockResolvedValueOnce({ ok: true, json: async () => ({ settings: { production_bible: project } }) });
  vi.stubGlobal('fetch', fetchSettings);
  useCanvasStore.setState({ canvasSettings: { production_bible: project } });
  act(() => root.render(createElement(CreativeSpecsCard, {
    action: { action: 'ask_specs', label: '创作规格', questions: [{ id: 'ratio', header: '画幅', options: [{ label: '1:1（推荐）' }] }] },
    isLastMessage: true, isRunBusy: false, onSendPrompt: async () => true,
  })));
  act(() => host.querySelector<HTMLInputElement>('input[type=checkbox]')!.click());
  await act(async () => byText('确认并继续').click());
  expect(JSON.parse(fetchSettings.mock.calls[0][1].body).specs_guard).toEqual({
    expected: project, keys: ['default_ratio'],
  });
  await act(async () => byText('撤销默认值更改').click());
  const undo = JSON.parse(fetchSettings.mock.calls[1][1].body);
  expect(undo.specs_guard).toEqual({ expected: saved });
  expect(Object.keys(undo.settings.production_bible)).toEqual(['updated_at']);
  expect(useCanvasStore.getState().canvasSettings.production_bible).toEqual(project);
});

function messageCard(message: ReceptionMessage, nodesById = new Map(), prevMessage: ReceptionMessage | null = null) {
  const onFocusNode = vi.fn();
  const onRevertRun = vi.fn();
  act(() => root.render(createElement(ChatMessageCard, {
    message, nodesById, nodesByTitle: new Map(), reactions: [], isLastMessage: true, summaryOpen: true,
    prevMessage, onFocusNode, onRevertRun,
  } as unknown as ChatMessageCardProps)));
  return { onFocusNode, onRevertRun };
}

it('renders past approval and removed nodes as historical text, not active actions', () => {
  const step = parseAgentStep({ step: 1, summary: '等待确认 1 项生成', status: 'done', node_ids: ['blue'], node_titles: { blue: '蓝调封面' } })!;
  messageCard({ id: 'e', role: 'assistant', content: '已跳过', runId: 'r', createdAt: '', reverted: true, steps: [step] });
  expect(host.textContent).toContain('蓝调封面 · 撤销后不可用');
  expect(host.textContent).toContain('已执行撤销，详情待核');
  expect(host.textContent).not.toContain('等待确认');
  expect(host.textContent).toContain('曾请求确认');
  expect(byText('定位节点')).toBeUndefined();
  expect(byText('查看')).toBeUndefined();
});

it('renders exactly one confirmed stop receipt with only live targets and the guarded undo action', () => {
  recordStopReceipt('a', 'r', null);
  recordStopReceipt('a', 'r', { status: 'completed' });
  expect(useRuntimeStore.getState().messagesByThread.a ?? []).toHaveLength(0);
  const receipt = { status: 'cancelled', stop_content: '保留 2 项已写入的改动',
    cost_cny: 0.003054, cost_basis: 'pending', generation_outcomes: { completed: 1, cancelled: 2 },
    changeset_summary: { created: 2, updated: 0, deleted: 0, connected: 0, grouped: 0, layout: 0, generated: 0, total: 2 }, selected_node_ids: ['blue','deleted'] };
  recordStopReceipt('a', 'r', receipt);
  recordStopReceipt('a', 'r', receipt);
  const messages = useRuntimeStore.getState().messagesByThread.a;
  expect(messages).toHaveLength(1);
  const { onFocusNode, onRevertRun } = messageCard(messages[0], new Map([['blue', useCanvasStore.getState().nodes[0]]]));
  act(() => byText('blue').click());
  expect(host.textContent).toContain('结算中');
  expect(host.textContent).toContain('¥0.003054');
  expect(host.textContent).toContain('生成成功 1');
  act(() => useRuntimeStore.getState().setRunCost('r', { spentCny: 0.333, budgetCny: null,
    generationOutcomes: { completed: 2, cancelled: 1 }, settledNodeIds: ['late', 'blue'],
    breakdown: { generation: 0.33, llm: 0.003, tools: 0 }, reconciled: true, replyId: 'msg_stop_r', costBasis: 'exact_usage' }));
  expect(useRuntimeStore.getState().messagesByThread.a[0].costCny).toBe(0.333);
  const undo = () => act(() => byText('撤销本轮 2 项').click());
  const previewButton = (label: string) => [...document.querySelectorAll<HTMLButtonElement>('[data-confirm-dialog] button')]
    .find(button => button.textContent === label)!;
  undo();
  expect(document.querySelector('[data-confirm-dialog]')?.textContent).toContain('新建 2');
  act(() => previewButton('取消').click());
  expect(onRevertRun).not.toHaveBeenCalled();
  undo();
  act(() => previewButton('确认撤销').click());
  expect(onRevertRun).toHaveBeenCalledTimes(1);
  expect(onFocusNode).toHaveBeenCalledWith('blue');
  expect(byText('deleted')).toBeUndefined();
  expect(onRevertRun).toHaveBeenCalledWith('r');
  const updated = useRuntimeStore.getState().messagesByThread.a[0];
  expect(updated.selectedNodeIds).toEqual(['blue', 'deleted', 'late']);
  const card = messageCard({ ...updated, reverted: true,
    revertSummary: { restored: 1, skipped: 1, retained: [{ node_id: 'late', title: '晚到图片', reason: '有手动修改' }] },
  }, new Map([['late', { data: { title: '晚到图片' } }]]));
  expect(host.textContent).toContain('停止时 · 保留 2 项已写入的改动');
  expect(host.textContent).toContain('最新结果 · 生成成功 2');
  expect(host.textContent).toContain('部分撤销 · 已恢复 1 · 保留 1');
  expect(host.textContent).toContain('晚到图片 · 有手动修改');
  act(() => byText('晚到图片').click());
  expect(card.onFocusNode).toHaveBeenCalledWith('late');
  expect(byText('撤销本轮 2 项')).toBeUndefined();
});

it('dismissing the specification card and using the quick start both leave defaults untouched', async () => {
  const save = vi.fn();
  const send = vi.fn().mockResolvedValue(true);
  useCanvasStore.setState({ updateCanvasSettings: save });
  act(() => root.render(createElement(CreativeSpecsCard, {
    action: { action: 'ask_specs', label: '创作规格', questions: [
      { id: 'ratio', header: '画幅', options: [{ label: '1:1（推荐）' }] },
      { id: 'style', header: '风格', options: [{ label: '水彩（推荐）' }] },
    ] },
    isLastMessage: true, isRunBusy: false, onSendPrompt: send,
  })));
  act(() => byText('暂不选').click());
  expect(send).not.toHaveBeenCalled();
  act(() => byText('重新展开').click());
  await act(async () => byText('按推荐规格直接开始').click());
  expect(send).toHaveBeenCalledOnce();
  expect(save).not.toHaveBeenCalled();
});

it('does not offer a full replay after a partial success or the loss of an original target', () => {
  const request: ReceptionMessage = { id: 'u', role: 'user', content: '修改两张图', createdAt: '' };
  const failed: ReceptionMessage = { id: 'a', role: 'assistant', runId: 'r', content: '服务超时', isError: true, createdAt: '' };
  messageCard(failed, new Map(), request);
  expect(byText('重试')).toBeDefined();
  messageCard({ ...failed, generationOutcomes: { completed: 1, failed: 1 } }, new Map(), request);
  expect(host.textContent).toContain('失败节点单独重试');
  expect(byText('重试')).toBeUndefined();
  messageCard(failed, new Map(), { ...request, selectedNodeIds: ['missing'] });
  expect(host.textContent).toContain('原引用已变化');
  expect(byText('重试')).toBeUndefined();
});

it('ignores a late confirmation when a later batch or a new run is already active', () => {
  useRuntimeStore.setState({ taskBoard: tasks, activeRunsByThread: {} });
  const current = captureApprovalGuard('c', 'r', 'a', tasks.map((task) => task.id));
  expect(current()).toBe(true);
  useRuntimeStore.setState({ taskBoard: [{ ...tasks[0], id: 'next', batchId: 2 }] });
  expect(current()).toBe(false);
  useRuntimeStore.setState({ taskBoard: [], activeRunsByThread: { a: { runId: 'r2', status: 'running' } } });
  expect(current()).toBe(false);
});

it('skips only the displayed batch in both approval views and disables an empty card', () => {
  render();
  act(() => byText('全部跳过').click());
  expect(handlers.onReject).toHaveBeenLastCalledWith('r', ['blue', 'warm']);
  reload([tasks[1]]);
  act(() => byText('跳过生成').click());
  expect(handlers.onReject).toHaveBeenLastCalledWith('r', ['warm']);
  act(() => useRuntimeStore.setState({ taskBoard: [] }));
  render([]);
  expect(byText('等待同步清单')?.disabled).toBe(true);
  expect(handlers.onReject).toHaveBeenCalledTimes(2);
});

it('keeps reconciliation when the stop receipt is delivered last or redelivered with more details', () => {
  const receipt = { status: 'cancelled', stop_content: '已停止后续任务', cost_cny: 0, cost_basis: 'pending' };
  useRuntimeStore.getState().setRunCost('settled', {
    spentCny: 0.7, budgetCny: null, breakdown: { generation: 0.7, llm: 0, tools: 0 },
    reconciled: true, costBasis: 'exact_usage', replyId: 'msg_stop_settled', generationOutcomes: { completed: 1 },
  });
  recordStopReceipt('a', 'settled', receipt);
  recordStopReceipt('a', 'settled', { ...receipt, stop_content: '已停止后续任务，保留已完成内容' });
  const messages = useRuntimeStore.getState().messagesByThread.a;
  expect(messages).toHaveLength(1);
  expect(messages[0]).toMatchObject({
    content: '已停止后续任务，保留已完成内容', costCny: 0.7, costBasis: 'exact_usage', generationOutcomes: { completed: 1 },
  });

  recordStopReceipt('a', 'delayed', { status: 'cancelled', stop_content: receipt.stop_content });
  recordStopReceipt('a', 'delayed', { ...receipt, cost_cny: 0.25 });
  expect(useRuntimeStore.getState().messagesByThread.a[1].costCny).toBe(0.25);
});

it.each([false, true])('over-budget approval moves to the checklist without submitting, floating=%s', (floating) => {
  const cost = { breakdown: { generation: 0, llm: 0, tools: 0 }, spentCny: 0.1, budgetCny: 0.65, reservedCny: 0.2 };
  useRuntimeStore.setState({ runCostByRunId: { r: cost } });
  if (floating) {
    act(() => root.render(createElement(FloatingWaitingApprovalCard, {
      approvalRunId: 'r', approvalTitles: [], minimized: false, setMinimized: vi.fn(), onOpenDrawer: vi.fn(), ...handlers,
    })));
  } else render();
  expect(checked()).toEqual(['true', 'true']);
  const adjust = () => Array.from(host.querySelectorAll('button')).find(b => b.textContent === '调整所选')!;
  const focus = vi.spyOn(boxes()[0], 'focus');
  act(() => adjust().click());
  expect(focus).toHaveBeenCalled();
  expect(handlers.onApprove).not.toHaveBeenCalled();
  expect(checked()).toEqual(['true', 'true']);
  act(() => boxes()[1].click());
  expect(host.textContent).toContain('所选执行后预计剩余 ¥0.00');
  act(() => useRuntimeStore.setState({ runCostByRunId: { r: { ...cost, spentCny: 0.3 } } }));
  act(() => adjust().click());
  expect(handlers.onApprove).not.toHaveBeenCalled();
  act(() => useRuntimeStore.setState({ runCostByRunId: { r: cost } }));
  act(() => byText(floating ? '批准可用' : '批准所选').click());
  expect(handlers.onApprove).toHaveBeenCalledTimes(1);
  expect(handlers.onApprove).toHaveBeenCalledWith('r', expect.objectContaining({ approvedTaskIds: ['blue'] }));
});

it('announces the active thread and changes in outcomes without percentage or timer chatter', () => {
  const item = { ...tasks[0], status: 'running' as const, awaitingApproval: false, progress: 10 };
  useRuntimeStore.setState({
    activeRunsByThread: { a: { runId: 'r', status: 'running' } },
    taskBoard: [item, { ...item, id: 'other', runId: 'other', status: 'failed' }],
  });
  act(() => root.render(createElement(RunStatusAnnouncement)));
  const status = host.querySelector('[role=status]')!;
  expect(status.textContent).toBe('未结束 1');
  const observer = new MutationObserver(() => {});
  observer.observe(status, { subtree: true, childList: true, characterData: true });
  act(() => useRuntimeStore.setState({ taskBoard: [{ ...item, progress: 99 }] }));
  expect(observer.takeRecords()).toHaveLength(0);
  observer.disconnect();
  act(() => useRuntimeStore.setState({ taskBoard: [{ ...item, status: 'failed' }, { ...item, id: 'done', status: 'completed' }] }));
  expect(status.textContent).toBe('成功 1 · 失败 1');
  act(() => useRuntimeStore.setState({ activeRunsByThread: { a: { runId: 'r', status: 'waiting_approval' } } }));
  expect(status.textContent).toBe('等待确认');
  act(() => useCanvasStore.setState({ activeThreadId: 'b' }));
  expect(status.textContent).toBe('');
});

it('keeps a single move direct and rejects a preview from a different thread', () => {
  const revert = vi.fn();
  const action = (summary: Record<string, unknown>) => act(() => root.render(createElement(RunUndoAction, {
    runId: 'r', nodesById: new Map(useCanvasStore.getState().nodes.map(n => [n.id, n])),
    busy: false, disabled: false, onRevertRun: revert,
    summary: parseChangesetSummary({ changed_node_ids: ['blue'], ...summary }),
  })));
  action({ moved: 1 });
  act(() => byText('撤销本轮 1 项').click());
  expect(revert).toHaveBeenCalledTimes(1);
  action({ generated: 1, changed_node_versions: { blue: 2 } });
  act(() => byText('撤销本轮 1 项').click());
  const dialog = document.querySelector('[data-confirm-dialog]')!;
  expect(dialog.textContent).toContain('本轮 v2');
  useCanvasStore.setState({ activeThreadId: 'b' });
  act(() => Array.from(dialog.querySelectorAll('button')).find(b => b.textContent === '确认撤销')!.click());
  expect(revert).toHaveBeenCalledTimes(1);
});

it('shares an in-flight undo lock across floating and drawer callbacks', async () => {
  const request = vi.fn().mockResolvedValue({ ok: true, json: async () => ({
    run_id: 'r', reverted: 1, finished: true, skipped: [], revert_summary: { restored: 1, skipped: 0, retained: [] },
  }) });
  vi.stubGlobal('fetch', request);
  const calls: Array<ReturnType<typeof useRunRevert>['revert']> = [];
  function Surface({ index }: { index: number }) {
    calls[index] = useRunRevert(false).revert;
    return null;
  }
  act(() => root.render([0, 1].map(index => createElement(Surface, { key: index, index }))));
  await act(async () => { await Promise.all(calls.map(revert => revert('r'))); });
  expect(request).toHaveBeenCalledTimes(1);
  expect(request.mock.calls[0][0]).toContain('/canvases/c/runs/r/revert');
});

it.each(['success', 'error', 'stopped'])('keeps failure targets and undo available on a partial %s receipt', kind => {
  useRuntimeStore.setState({ taskBoard: [
    { ...tasks[0], awaitingApproval: false, status: 'failed' },
    { ...tasks[1], awaitingApproval: false, status: 'completed' },
    { ...tasks[1], id: 'other', runId: 'another', awaitingApproval: false, status: 'failed' },
  ] });
  const { onFocusNode } = messageCard({
    id: 'partial', runId: 'r', role: kind === 'stopped' ? 'system_stopped' : 'assistant',
    isError: kind === 'error', content: '已返回结果', createdAt: '',
    changesetSummary: parseChangesetSummary({ updated: 1, changed_node_ids: ['warm'] }),
    generationOutcomes: { completed: 1, failed: 1 },
  }, new Map(useCanvasStore.getState().nodes.map(node => [node.id, node])));
  expect(host.textContent).toContain('生成失败 1 · 生成成功 1');
  expect(byText('撤销本轮 1 项').getAttribute('aria-haspopup')).toBe('dialog');
  expect(byText('重试')).toBeUndefined();
  const button = byText('定位失败项');
  expect(button.getAttribute('aria-label')).toContain('blue');
  act(() => button.click());
  expect(onFocusNode).toHaveBeenCalledWith('blue');
  expect(fetch).not.toHaveBeenCalled();
});
