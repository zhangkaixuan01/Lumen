// @vitest-environment jsdom
import { act, createElement } from 'react';
import { createRoot } from 'react-dom/client';
import { expect, it, vi } from 'vitest';
import { CandidateComparisonCard } from '@/components/chat/CandidateComparisonCard';
import { useCanvasStore } from '@/store/useCanvasStore';
import { composerFactsKey } from '@/lib/mediaFacts';
import type { LumenMediaNode } from '@/types/canvas';

function node(id: string, version = 1): LumenMediaNode {
  return { id, type: 'mediaNode', position: { x: 0, y: 0 }, data: {
    modality: 'text', title: '返航', prompt: '', executionMode: 'agent', output: { text: '灯塔', active_version: version },
  } };
}

it('chooses locally, keeps unsent notes, and requires a new selection after a version change', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const original = useCanvasStore.getState();
  const el = document.createElement('div');
  const root = createRoot(el);
  const send = vi.fn().mockResolvedValueOnce(false).mockResolvedValue(true);
  const focus = vi.fn();
  const render = (version: number, reply?: string, readOnly = false) => act(() => {
    root.render(createElement(CandidateComparisonCard, {
      action: { action: 'compare_candidates', label: '选片', nodeIds: ['a','b'] },
      nodesById: new Map([['a', node('a')], ['b', node('b', version)]]),
      onSendPrompt: send, onFocusNode: focus, onPreviewNode: vi.fn(),
      readOnly, isRunBusy: false, nextMessageContent: reply,
    }));
  });
  const option = () => el.querySelector<HTMLButtonElement>('[aria-label="选择方案 B"]')!;
  const submit = () => Array.from(el.querySelectorAll('button')).find(b => b.textContent === '发送并继续')!;
  try {
    useCanvasStore.setState({ canvasSettings: { ...original.canvasSettings, generation_mode: 'auto' } });
    render(1, undefined, true);
    expect(option().disabled).toBe(true);
    render(1);
    act(() => option().click());
    expect(focus).toHaveBeenCalledWith('b');
    expect(send).not.toHaveBeenCalled();
    expect(el.textContent).toContain('仅确认方向');
    expect(el.textContent).not.toContain('换方向重抽');
    const input = el.querySelector('input')!;
    act(() => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(input, '只调整光线');
      input.dispatchEvent(new Event('input', { bubbles: true }));
    });
    expect(el.textContent).toContain('自动生成并计费');
    expect(composerFactsKey(node('b', 1))).not.toBe(composerFactsKey(node('b', 2)));
    render(2);
    expect(submit().disabled).toBe(true);
    expect(el.textContent).toContain('版本已变化');
    act(() => option().click());
    await act(async () => submit().click());
    expect(send).toHaveBeenCalledWith(expect.stringContaining('只调整光线'), ['b'], expect.objectContaining({
      turnBinding: expect.objectContaining({ candidate: expect.objectContaining({ slot: 'B', version: 2, confirm_only: false }) }),
    }));
    expect(input.value).toBe('只调整光线');
    await act(async () => submit().click());
    expect(send).toHaveBeenCalledTimes(2);
    expect(submit()).toBeUndefined();
    expect(option().disabled).toBe(true);
  } finally {
    act(() => root.unmount());
    useCanvasStore.setState(original, true);
    vi.unstubAllGlobals();
  }
});

it('restores B when titles are identical and leaves a bare duplicate title undecided', () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const el = document.createElement('div');
  const root = createRoot(el);
  try {
    for (const nextMessageContent of ['[返航]', '方案 B 不合适，请比较两版', '不要选择方案 A', '我选定方案 B [返航]']) {
      act(() => root.render(createElement(CandidateComparisonCard, {
        action: { action: 'compare_candidates', label: '选片', nodeIds: ['a','b'] },
        nodesById: new Map([['a', node('a')], ['b', node('b')]]),
        onSendPrompt: vi.fn(), onFocusNode: vi.fn(), onPreviewNode: vi.fn(),
        isRunBusy: false, nextMessageContent,
      })));
      const picked = el.querySelector('button[aria-pressed=true]');
      if (!nextMessageContent.startsWith('我选定')) expect(picked).toBeNull();
      else expect(picked?.getAttribute('aria-label')).toBe('选择方案 B');
    }
  } finally {
    act(() => root.unmount());
    vi.unstubAllGlobals();
  }
});

it('does not submit a deleted live candidate while its chat summary is still mounted', () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const original = useCanvasStore.getState();
  const el = document.createElement('div');
  const root = createRoot(el);
  const send = vi.fn();
  try {
    useCanvasStore.setState({ nodes: [node('a'), node('b')], graphMetaVersion: 10 });
    act(() => root.render(createElement(CandidateComparisonCard, {
      action: { action: 'compare_candidates', label: '选片', nodeIds: ['a', 'b'] },
      nodesById: new Map([['a', node('a')], ['b', node('b')]]),
      onSendPrompt: send, onFocusNode: vi.fn(), onPreviewNode: vi.fn(), isRunBusy: false,
    })));
    act(() => el.querySelector<HTMLButtonElement>('[aria-label="选择方案 B"]')!.click());
    act(() => useCanvasStore.setState({ nodes: [node('a')], graphMetaVersion: 11 }));
    const submit = Array.from(el.querySelectorAll('button')).find(b => b.textContent === '确认选稿')!;
    expect(submit.disabled).toBe(true);
    expect(el.querySelector<HTMLButtonElement>('[aria-label="选择方案 B"]')!.disabled).toBe(true);
    act(() => submit.click());
    expect(send).not.toHaveBeenCalled();
  } finally {
    act(() => root.unmount());
    useCanvasStore.setState(original, true);
    vi.unstubAllGlobals();
  }
});

it('confirms a candidate without implying permission for another media task', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const el = document.createElement('div');
  const root = createRoot(el);
  const send = vi.fn();
  try {
    act(() => root.render(createElement(CandidateComparisonCard, {
      action: { action: 'compare_candidates', label: '选片', nodeIds: ['a', 'b'] },
      nodesById: new Map([['a', node('a')], ['b', node('b')]]),
      onSendPrompt: send, onFocusNode: vi.fn(), onPreviewNode: vi.fn(), isRunBusy: false,
    })));
    act(() => el.querySelector<HTMLButtonElement>('[aria-label="选择方案 B"]')!.click());
    const submit = Array.from(el.querySelectorAll('button')).find(b => b.textContent === '确认选稿')!;
    await act(async () => submit.click());
    expect(send).toHaveBeenCalledWith(expect.stringContaining('方案 B [返航]，仅确认'), ['b'], expect.objectContaining({
      turnBinding: expect.objectContaining({ candidate: expect.objectContaining({ slot: 'B', version: 1, confirm_only: true }) }),
    }));
    expect(send.mock.calls[0][0]).toContain('不要改动画布或启动生成');
  } finally {
    act(() => root.unmount());
    vi.unstubAllGlobals();
  }
});

it('restores the exact candidate and distinguishes the original review, accepted version and later same-number change', async () => {
  const { parseClientAction } = await import('@/store/runtimePayloads');
  const { previewChecksum } = await import('@/lib/delivery');
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const original = useCanvasStore.getState();
  const host = document.createElement('div');
  const root = createRoot(host);
  const candidate = { slot: 'B', node_id: 'b', evaluation_version: 1, version: 2, version_id: null,
    draft: null, source_run_id: 'run', preview_checksum: previewChecksum('灯塔'), confirm_only: true };
  const action = parseClientAction({
    action: 'compare_candidates', node_ids: ['a', 'b', 'c'], run_id: 'run', options: ['', '原短评', ''],
    receipts: { b: { content: '1'.repeat(64), version: 1, preview_checksum: previewChecksum('评稿') } },
  })!;
  const show = (id: string, text: string, version: number | null) => {
    const selected = node(id, version ?? undefined);
    if (version === null) delete selected.data.output!.active_version;
    selected.data.output!.text = text;
    const other = node('c');
    other.position.x = -400;
    act(() => {
      useCanvasStore.setState({ nodes: [other, selected], graphMetaVersion: useCanvasStore.getState().graphMetaVersion + 1 });
      root.render(createElement(CandidateComparisonCard, {
        action, nodesById: new Map([[id, selected], ['c', other]]),
        isRunBusy: false, nextMessageContent: '我选定方案 B [返航]', nextChoice: candidate,
        onFocusNode: vi.fn(), onPreviewNode: vi.fn(), onSendPrompt: vi.fn(),
      }));
    });
  };
  try {
    show('b', '灯塔', 2);
    expect(host.textContent).toContain('评价基于 v1 · 当前 v2');
    expect(host.textContent).toContain('原短评');
    expect(host.querySelector('[aria-pressed="true"]')?.getAttribute('aria-label')).toBe('选择方案 B');
    show('b', '同版本不同正文', 2);
    expect(host.textContent).toContain('确认时 v2 · 当前内容已变化');
    expect(host.querySelector('[aria-pressed="true"]')).toBeNull();
    show('b', '灯塔', 3);
    expect(host.textContent).toContain('当前 v3');
    expect(host.querySelector('[aria-pressed="true"]')).toBeNull();
    // The server can resolve a row number even if a legacy client snapshot
    // has no version pointers. A missing number is not proof of a change.
    show('b', '灯塔', null);
    expect(host.textContent).toContain('当前版本未编号');
    expect(host.textContent).not.toContain('当前内容已变化');
    expect(host.textContent).toContain('已选方案');
    show('b', '新内容', null);
    expect(host.textContent).toContain('当前内容已变化');
    show('b', '灯塔', 2);
    expect(host.querySelector('[aria-pressed="true"]')?.getAttribute('aria-label')).toBe('选择方案 B');
    show('d', '灯塔', 2);
    expect(host.querySelector('[aria-pressed="true"]')).toBeNull();
    expect(host.textContent).not.toContain('原短评');
  } finally {
    act(() => root.unmount());
    useCanvasStore.setState(original, true);
    vi.unstubAllGlobals();
  }
});
