// @vitest-environment jsdom
import { act, createElement, useRef } from 'react';
import { createRoot } from 'react-dom/client';
import { afterEach, expect, it, vi } from 'vitest';
import { captureTurn, imageUseHint, pendingExclusion } from '@/components/chat/turnBinding';
import { groupInputs, groupParentRequests } from '@/components/canvas/nodes/groupExecution';
import { GroupRunDialog, planChanges } from '@/components/canvas/nodes/GroupRunDialog';
import { activityParts, buildChangesetSummaryParts } from '@/components/chat/chatHelpers';
import { canAutoFocus, observeGestures } from '@/hooks/canvasStream/viewport';
import { useDialogFocus } from '@/hooks/useDialogFocus';
import { mergeStep, mergeStepSnapshot } from '@/store/agentSteps';
import { parseAgentStep, parseCostState, withReconciledCost } from '@/store/runtimePayloads';
import type { AgentChangesetSummary, CharacterCardItem, LumenNode, ReceptionMessage } from '@/types/canvas';
import * as elements from '@/api/canvasElements';
import { useCanvasStore } from '@/store/useCanvasStore';
import type { GroupPlan, GroupCommand } from '@/api/canvasElements';

const image = (id: string, x: number, title = '新芽') => ({
  id, type: 'mediaNode', position: { x, y: 10 },
  data: { title, modality: 'image', output: { active_version_id: id + '-v1' } },
} as LumenNode);
const cards = [{ id: 'role', name: '新芽', aliases: ['新 芽'] }] as CharacterCardItem[];

afterEach(() => {
  document.body.replaceChildren();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

it('keeps literal, node and character references separate even with aliases, spaces and email addresses', () => {
  const capture = (text: string, refs: string[], picked: string[], literal: string[] = []) =>
    captureTurn(text, [image('a', 2, '新 芽')], refs, [], cards, picked, literal);
  expect(capture('请看 @新 芽。', ['a'], []).characterIds).toEqual([]);
  expect(capture('请看 @新 芽。', ['a'], []).turnBinding?.literal_character_ids).toEqual(['role']);
  expect(capture('请看 @新 芽。', ['a'], ['role']).characterIds).toEqual(['role']);
  expect(capture('请看 @新 芽 和 @新芽。', ['a'], []).characterIds).toEqual(['role']);
  expect(capture('请照录 @新 芽。', [], [], ['role']).characterIds).toEqual([]);
  expect(capture('a@新芽.com', [], []).characterIds).toEqual([]);
  expect(capture('主角是「新芽」', [], []).characterIds).toEqual(['role']);
});

it('captures version and order at submission, with separate steer, retry and overlapping cases', () => {
  const text = '左边只借色温，改右边背包为绿色。不要使用排除图，不要增加连线。先确认范围。';
  const one = image('one', 100);
  const two = image('two', 0);
  const invoke = (retry?: ReturnType<typeof captureTurn>) =>
    captureTurn(text, [one, two], [], ['one','two'], [], [], [], retry);
  const original = invoke();
  expect(original.turnBinding).toMatchObject({ image_order: ['two','one'], image_versions: { one: 'one-v1', two: 'two-v1' } });
  one.position.x = -20;
  expect(invoke(original).turnBinding).toEqual(original.turnBinding);
  expect(invoke().turnBinding?.image_order).toEqual(['one','two']);
  one.position.x = 0;
  expect(invoke().turnBinding?.ambiguous_pair).toBe(true);
  expect(imageUseHint(text, '左')).toBe('只借描述');
  expect(imageUseHint(text, '右')).toBe('修改');
  expect(imageUseHint('不要修改右图', '右')).toBe('提示');
  const candidates = [{ id: 'c', title: '排除 · 旧稿' }];
  const issue = pendingExclusion(text, candidates)!;
  expect(issue.candidates).toEqual(candidates);
  expect(text.slice(issue.start, issue.start + issue.token.length)).toBe('排除图');
  expect(pendingExclusion(text.replace('排除图', '排除 · 旧稿'), candidates)).toBeUndefined();
  expect(pendingExclusion('不要使用左图', [])).toBeUndefined();
});

it('distinguishes member replacement from a prompt change even with a constant count', () => {
  const before = { items: [{ id: 'a', title: '甲', prompt: 'old' }, { id: 'b', title: '乙' }] } as GroupPlan;
  const after = { items: [{ id: 'a', title: '甲', prompt: 'new' }, { id: 'c', title: '丙' }] } as GroupPlan;
  expect(planChanges(before, after)).toEqual(['甲 · 提示词由「old」改为「new」', '新增 · 丙', '移出 · 乙']);
  const edge = { source: 'a', target: 'b' };
  const linked = groupInputs(new Set(['b']), [
    { ...edge, data: { relation: 'derived' } },
    { ...edge, data: { slot: 'first_frame' } }, { ...edge, data: { slot: 'last_frame' } },
  ]).get('b')!;
  expect(linked.links.map(link => link.slot)).toEqual(['first_frame', 'last_frame']);
  expect([...linked.ids]).toEqual(['b', 'a']);
  expect(groupParentRequests([], new Map())).toEqual({});
  expect(groupParentRequests(['a'], new Map())).toBeUndefined();
});

it('protects an active editor, modal, follower, held pointer and IME even past the idle threshold', () => {
  vi.spyOn(document, 'hasFocus').mockReturnValue(true);
  const state = { canvasToolMode: 'select', followingUserId: null, localEditingNodeId: null,
    fullscreenNodeId: null, refPickSession: null } as const;
  const ctrl = new AbortController();
  const interacting = observeGestures(ctrl.signal);
  try {
    expect(canAutoFocus(state, 3000, interacting())).toBe(true);
    expect(canAutoFocus(state, 2999, false)).toBe(false);
    for (const block of [{ localEditingNodeId: 'a' }, { followingUserId: 'other' }, { fullscreenNodeId: 'n' }]) {
      expect(canAutoFocus({ ...state, ...block }, 6000, false)).toBe(false);
    }
    const field = document.body.appendChild(document.createElement('textarea'));
    field.focus();
    expect(canAutoFocus(state, 6000, false)).toBe(false);
    field.blur();
    for (const [begin, end] of [['pointerdown','pointercancel'], ['compositionstart','compositionend']]) {
      window.dispatchEvent(new Event(begin));
      expect(canAutoFocus(state, 6000, interacting())).toBe(false);
      window.dispatchEvent(new Event(end));
      expect(canAutoFocus(state, 6000, interacting())).toBe(true);
    }
    field.setAttribute('aria-modal', 'true');
    expect(canAutoFocus(state, 6000, false)).toBe(false);
    vi.spyOn(document, 'hasFocus').mockReturnValue(false);
    field.remove();
    expect(canAutoFocus(state, 6000, false)).toBe(false);
  } finally { ctrl.abort(); }
});

it.each([false, true])('cycles keyboard focus, ignores disabled controls, restores the entry or stage (removed %s)', removed => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  vi.spyOn(HTMLElement.prototype, 'getClientRects').mockReturnValue([new DOMRect(0,0,50,20)] as unknown as DOMRectList);
  const stage = document.body.appendChild(document.createElement('div'));
  stage.setAttribute('data-canvas-stage','');
  stage.tabIndex = -1;
  const trigger = stage.appendChild(document.createElement('button'));
  const root = createRoot(document.body.appendChild(document.createElement('div')));
  function Dialog() {
    const ref = useRef<HTMLDivElement>(null);
    useDialogFocus(ref, true);
    return createElement('div', { ref, 'aria-modal': true },
      createElement('button', {}, 'first'), createElement('button', { disabled: true }, 'disabled'),
      createElement('button', {}, 'last'),
      createElement('div', { contentEditable: true, suppressContentEditableWarning: true }, 'editor'),
      createElement('div', { contentEditable: true, tabIndex: -1, suppressContentEditableWarning: true }, 'skip'));
  }
  trigger.focus();
  act(() => root.render(createElement(Dialog)));
  const tab = (shiftKey = false) => document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Tab', shiftKey, cancelable: true }));
  expect(document.activeElement?.textContent).toBe('first');
  tab(true);
  expect(document.activeElement?.textContent).toBe('editor');
  tab(true);
  expect(document.activeElement?.textContent).toBe('last');
  tab();
  expect(document.activeElement?.textContent).toBe('editor');
  tab();
  expect(document.activeElement?.textContent).toBe('first');
  if (removed) trigger.remove();
  act(() => root.unmount());
  expect(document.activeElement).toBe(removed ? stage : trigger);
});

it('prevents delayed progress from reopening a terminal step or erasing a parallel action', () => {
  const step = (status: string, attempt = 1, n = 1) => parseAgentStep({ step: n, status, attempt, summary: '检查' })!;
  const parallel = mergeStep([step('running')], step('running', 1, 2));
  const live = mergeStep(parallel, step('done'));
  expect(mergeStep(live, step('running'))).toBe(live);
  expect(mergeStepSnapshot(live, parallel)).toBe(live);
  expect(live[1].status).toBe('running');
  const second = mergeStep(live, step('running', 2));
  expect(second[0].status).toBe('running');
  expect(mergeStep(second, step('done', 1))).toBe(second);
  const event = parseAgentStep({ event_id: '4-1', summary: '检查' })!;
  const distinct = parseAgentStep({ event_id: '4-2', summary: '检查' })!;
  expect(mergeStep(mergeStep([event], event), distinct)).toHaveLength(2);
  const raw = parseAgentStep({ summary: '检查' })!;
  expect(mergeStep([raw], raw)).toHaveLength(2);
});

it('keeps stopped facts separate from latest outcomes and omits invented updates on legacy messages', () => {
  const msg = { id: 's', role: 'system_stopped', content: '停止时已受理 1', selectedNodeIds: ['a'] } as ReceptionMessage;
  const cost = parseCostState({ reconciled: true, reply_id: 's', generation_outcomes: { completed: 2 },
    spent_cny: 1, settled_node_ids: ['b','a', null] })!;
  expect(withReconciledCost(msg, cost)).toMatchObject({ content: msg.content,
    selectedNodeIds: ['a','b'], generationOutcomes: { completed: 2 } });
  expect(withReconciledCost({ ...msg, id: 'other' }, cost).selectedNodeIds).toEqual(['a']);
  const summary = { content: 1, moved: 1, connected: 1, updated: 2 } as AgentChangesetSummary;
  expect(activityParts(summary, 3)).toEqual(['涉及 3', '更新 1', '移动 1', '连线 1']);
  expect(buildChangesetSummaryParts(summary)).toEqual(['移动 1', '内容更新 1', '连线 1']);
  expect(activityParts(undefined, 2)).toEqual(['涉及 2']);
});


it('requires another confirmation after replacement and never auto-selects a new derived copy', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const oldShow = HTMLDialogElement.prototype.showModal;
  const oldClose = HTMLDialogElement.prototype.close;
  HTMLDialogElement.prototype.showModal = function () { this.open = true; };
  HTMLDialogElement.prototype.close = function () { this.open = false; };
  const canvas = useCanvasStore.getState();
  const root = createRoot(document.body.appendChild(document.createElement('div')));
  const item = (id: string, copy = false): GroupCommand => ({
    id, title: id, type: 'text', version: 1, inputs: [], copy, reason: '', cost: 0.0012,
    prompt: '稿件 ' + id, params: {}, model: 'priced',
  });
  const before: GroupPlan = { items: [item('A'), item('B')], selected: ['A','B'], fingerprint: 'original',
    waves: [['A','B']], parents: { A: [], B: [] } };
  const changed: GroupPlan = { items: [item('A', true), item('C')], selected: ['A'], fingerprint: 'changed',
    waves: [['A']], parents: { A: [] } };
  const none = { ...changed, selected: [], waves: [], parents: {}, fingerprint: 'none' };
  const approved = { ...changed, plan_id: 'grp_p', requests: { A: 'req_a' } };
  const load = vi.spyOn(elements, 'previewGroupPlan').mockResolvedValueOnce(before)
    .mockResolvedValueOnce(changed).mockResolvedValueOnce(none)
    .mockResolvedValueOnce(changed).mockResolvedValueOnce(approved);
  const execute = vi.fn();
  const confirm = () => document.querySelectorAll<HTMLButtonElement>('dialog button')[1];
  const boxes = () => [...document.querySelectorAll<HTMLInputElement>('dialog input[type=checkbox]')];
  try {
    useCanvasStore.setState({ canEditActiveCanvas: true, edges: [],
      nodes: [{ type: 'groupNode', id: 'g', data: { memberNodeIds: ['A','B'] } } as LumenNode] });
    await act(async () => root.render(createElement(GroupRunDialog, {
      id: 'g', title: '选集', onCancel: vi.fn(), onExecute: execute,
    })));
    expect(document.body.textContent).toContain('预估 ¥0.0024');
    await act(async () => confirm().click());
    expect(execute).not.toHaveBeenCalled();
    expect(document.body.textContent).toContain('范围已变化');
    expect(document.body.textContent).toContain('移出 · B');
    expect(boxes().map(b => b.checked)).toEqual([false, false]);
    expect(confirm().disabled).toBe(true);
    await act(async () => boxes()[0].click());
    expect(execute).not.toHaveBeenCalled();
    await act(async () => confirm().click());
    expect(load.mock.calls.at(-1)?.slice(0,3)).toEqual(['g', ['A'], 'changed']);
    expect(execute).toHaveBeenCalledExactlyOnceWith(approved);
  } finally {
    act(() => root.unmount());
    useCanvasStore.setState(canvas);
    HTMLDialogElement.prototype.showModal = oldShow;
    HTMLDialogElement.prototype.close = oldClose;
  }
});

it('keeps spatial exclusions and explicit names consistent with the backend', () => {
  for (const phrase of ['不使用左图', '排除掉左边图', '不要参考左图', '忽略左图']) {
    expect(imageUseHint(phrase, '左')).toBe('排除');
    expect(pendingExclusion(phrase, [])).toBeUndefined();
  }
  expect(pendingExclusion('不使用night图', [{ id: 'a', title: 'Night图' }])).toBeUndefined();
});

it('ignores duplicate terminal frames with titles and keeps parallel steps in their original step order', () => {
  const terminal = parseAgentStep({
    step: 9, status: 'done', summary: '读取', node_ids: ['a'], node_titles: { a: '甲' },
  })!;
  expect(mergeStep([terminal], { ...terminal, nodeTitles: { a: '甲' } })[0]).toBe(terminal);
  const restored = mergeStepSnapshot([terminal], [parseAgentStep({ step: 8, summary: '先读' })!]);
  expect(restored.map(s => s.step)).toEqual([8, 9]);
});

it('suppresses colliding aliases and shorter names when the backend rechecks a node token', () => {
  const catalog = [
    ...cards,
    { id: 'alias', name: '人物', aliases: ['新芽'] },
    { id: 'full', name: '新芽草图' },
  ] as CharacterCardItem[];
  const capture = (text: string) => captureTurn(text, [image('n', 0, '新芽草图')], ['n'], [], catalog, [], []);
  expect(capture('看 @新芽草图。').turnBinding?.literal_character_ids?.sort()).toEqual(['alias', 'full', 'role']);
  expect(capture('看 @新芽草图。人物用 @人物。').characterIds).toEqual(['alias']);
  expect(capture('看 @新芽草图。人物用 @人物。').turnBinding?.literal_character_ids).not.toContain('alias');
});

it('freezes a vertical pair at send time and avoids inferring an axis from incidental words', () => {
  const a = image('a', 420), b = image('b', 10);
  b.position.y = 300;
  const capture = (text: string, retry?: ReturnType<typeof captureTurn>) =>
    captureTurn(text, [b, a], ['b', 'a'], [], [], [], [], retry);
  const prompt = '上图只作参考，只改下图的背包。';
  const before = capture(prompt);
  expect(before.turnBinding).toMatchObject({ image_order: ['a', 'b'], image_versions: { a: 'a-v1', b: 'b-v1' } });
  expect(imageUseHint(prompt, '上')).toBe('只参考');
  expect(imageUseHint(prompt, '下')).toBe('修改');
  a.position.y = 300;
  expect(capture(prompt).turnBinding?.ambiguous_pair).toBe(true);
  a.position.y = 400;
  expect(capture(prompt, before).turnBinding).toEqual(before.turnBinding);
  expect(capture(prompt).turnBinding?.image_order).toEqual(['b', 'a']);
  expect(capture('上图只作参考，只改右图').tied).toBe(true);
  expect(capture('只改左图上方的字').turnBinding?.image_order).toEqual(['b', 'a']);
  expect(capture('上传图片，加上图片标题，保留「只改下图」').turnBinding).toBeUndefined();
});

it('resolves only the negative name span, preserving punctuation and surrounding copy', () => {
  const titles = [{ id: 'c', title: '排除 · 旧稿' }];
  for (const name of ['排除「旧稿」', '忽略“旧稿”', '不要使用排除', '排除旧稿图', '不要参考 "旧稿图"']) {
    const issue = pendingExclusion(name + '，保留主体', titles)!;
    expect(issue?.candidates).toEqual(titles);
    const amended = name.slice(0, issue.start) + titles[0].title + name.slice(issue.start + issue.token.length);
    expect(pendingExclusion(amended, titles)).toBeUndefined();
  }
  for (const text of ['忽略光线', '排除掉背景杂音', '忽略上图', '保留「排除旧稿图」']) {
    expect(pendingExclusion(text, titles)).toBeUndefined();
  }
});
