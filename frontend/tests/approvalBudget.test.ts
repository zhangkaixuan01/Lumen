// @vitest-environment jsdom
import { act, createElement } from 'react';
import { createRoot } from 'react-dom/client';
import { expect, it, vi } from 'vitest';
import { targetPreview } from '@/components/chat/TargetThumbnail';
import { ApprovalBudget, approvalBalance } from '@/components/chat/ApprovalBudget';
import { InlineWaitingApprovalBanner } from '@/components/chat/ApprovalCards';
import { getCostBasisMeta } from '@/components/audit/auditFormat';
import { useCanvasStore } from '@/store/useCanvasStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';

it('requotes an open approval when driving audio lands, changes length or is disconnected', () => {
  const original = useCanvasStore.getState();
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const el = document.createElement('div');
  const root = createRoot(el);
  const model = 'dashscope:wan2.2-s2v';
  const params = { duration: 5, resolution: '720p' };
  const update = (duration?: number) => act(() => useCanvasStore.setState({
    nodes: [
      { id: 'driver', type: 'mediaNode', position: { x: 0, y: 0 },
        data: { title: '音频', prompt: '', modality: 'audio', executionMode: 'agent', output: { duration } } },
      { id: 'video', type: 'mediaNode', position: { x: 100, y: 0 },
        data: { title: '视频', prompt: '', modality: 'video', executionMode: 'agent', model, params } },
    ],
  }));
  try {
    update();
    useCanvasStore.setState({ edges: [
      { id: 'edge', source: 'driver', target: 'video', data: { slot: 'audio_drive' } },
    ] });
    act(() => root.render(createElement(InlineWaitingApprovalBanner, {
      runId: 's2v', approvingRunId: null, rejectingRunId: null, onApprove: vi.fn(), onReject: vi.fn(),
      tasks: [{ id: 'v1', title: '视频', targetNodeId: 'video', runId: 's2v', awaitingApproval: true,
        status: 'pending', progress: 0, modality: 'video', modelSpec: model, params, estimatedCny: 16.74 }],
    })));
    expect(el.textContent).toContain('¥4.65');
    update(18000);
    expect(el.textContent).toContain('¥16.74');
    update(10);
    expect(el.textContent).toContain('¥9.30');
    act(() => useCanvasStore.setState({ edges: [] }));
    expect(el.textContent).toContain('¥4.65');
  } finally {
    act(() => root.unmount());
    useCanvasStore.setState(original, true);
    vi.unstubAllGlobals();
  }
});

it('shows the budget of the current run and updates the difference after selection changes', () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const before = useRuntimeStore.getState().runCostByRunId;
  const el = document.createElement('div');
  const root = createRoot(el);
  const render = (selected: number) =>
    act(() => root.render(createElement(ApprovalBudget, { runId: 'selected', selected })));
  try {
    render(6);
    expect(el.textContent).toBe('');
    act(() => useRuntimeStore.setState({
      runCostByRunId: {
        selected: { breakdown: { llm: 1, tools: 0, generation: 0 }, spentCny: 1, reservedCny: 2, budgetCny: 10 },
        other: { breakdown: { llm: 0, tools: 0, generation: 0 }, spentCny: 0, budgetCny: 30 },
      },
    }));
    expect(el.textContent).toContain('本轮预算 ¥10.00');
    expect(el.textContent).toContain('预计剩余 ¥1.00');
    expect(el.textContent).toContain('本次所选预计 ¥6.00');
    expect(el.textContent).toContain('其他预留 ¥2.00');
    render(7);
    expect(el.textContent).toContain('预计剩余 ¥0.00');
    render(9);
    expect(el.textContent).toContain('预计超出 ¥2.00');
    act(() => root.render(createElement(ApprovalBudget, { runId: 'selected', selected: 5, skipped: 3 })));
    expect(el.textContent).toContain('跳过项估价（未计入） ¥3.00');
    expect(el.textContent).toContain('本轮已用 ¥1.00');
    expect(el.textContent).toContain('预计剩余 ¥2.00');
    const details = el.querySelector('details')!;
    expect(details.open).toBe(false);
    expect(details.textContent).toContain('跳过项估价（未计入） ¥3.00');
    expect(details.textContent).not.toContain('预计剩余');
    details.querySelector('summary')!.click();
    expect(details.open).toBe(true);
    const summary = () => el.querySelector('[aria-live]')?.textContent;
    act(() => root.render(createElement(ApprovalBudget, { runId: 'selected', selected: 5, incomplete: true })));
    expect(summary()).toContain('已估价部分 ¥5.00');
    expect(summary()).toContain('所选费用待核对');
    expect(summary()).not.toContain('预计剩余');
    act(() => root.render(createElement(ApprovalBudget, { runId: 'selected', selected: 9, incomplete: true })));
    expect(summary()).toContain('预计超出 ¥2.00');
    act(() => root.render(createElement(ApprovalBudget, { runId: 'other', selected: 0, incomplete: true })));
    expect(summary()).toContain('所选费用待核对');
    expect(summary()).not.toContain('¥0.00');
    for (const status of [{ hasUnpriced: true }, { costBasis: 'unpriced' }, { costBasis: 'pending' }] as const) {
      act(() => useRuntimeStore.setState({
        runCostByRunId: { selected: {
          breakdown: { llm: 0, tools: 0, generation: 0 }, budgetCny: 10, spentCny: 0, ...status,
        } },
      }));
      render(3);
      expect(summary()).toContain('本次所选预计 ¥3.00');
      expect(summary()).not.toContain('预计剩余');
      expect(el.querySelector('details')?.textContent).toContain('本轮已用 待核算');
      expect(el.querySelector('details [title="¥0.000000"]')).toBeNull();
      render(12);
      expect(summary()).toContain('预计超出 ¥2.00');
    }
  } finally {
    act(() => root.unmount());
    useRuntimeStore.setState({ runCostByRunId: before });
    vi.unstubAllGlobals();
  }
});

it('distinguishes interrupted settlement from missing rates and pending costs', () => {
  expect(getCostBasisMeta('unknown', 'failed', 'worker_crash_orphan').full).toContain('执行进程中断');
  expect(getCostBasisMeta('unknown', 'failed').full).not.toContain('费率');
  expect(getCostBasisMeta('unknown', 'success', null, 'no_exact_pricing_table').full).toContain('费率');
  expect(getCostBasisMeta('zero', 'running').full).toContain('待结算');
  expect(getCostBasisMeta('zero', 'cancelled').full).toBe('未计费');
});

it('reuses extensionless previews without downloading the original video or audio', () => {
  const poster = '/media/preview?size=sm';
  expect(targetPreview('image', { url: poster })).toBe(poster);
  expect(targetPreview('video', { thumbnail_url: poster, url: '/file.mp4' })).toBe(poster);
  expect(targetPreview('video', { url: '/file.mp4' })).toBeUndefined();
  expect(targetPreview('video', { thumbnail_url: '/file.mp4', url: '/file.mp4' })).toBeUndefined();
  expect(targetPreview('audio', { url: '/file.mp3' })).toBeUndefined();
});

it('allows equality and the server tolerance, and treats a missing limit as unlimited', () => {
  const cost = { spentCny: 0.1, reservedCny: 0.2, budgetCny: 1, breakdown: { generation: 0, llm: 0, tools: 0 } };
  expect(approvalBalance(cost, 0.7)).toMatchObject({ over: false, balance: 0 });
  expect(approvalBalance(cost, 0.700001).over).toBe(false);
  expect(approvalBalance(cost, 0.700002).over).toBe(true);
  expect(approvalBalance(undefined, 1).over).toBe(false);
});
