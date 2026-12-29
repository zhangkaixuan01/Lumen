import { describe, expect, it } from 'vitest';
import { deliveryFacts, deliveryProblem, downloadReceipts } from '@/lib/delivery';
import { clearGenerationTimings, markGeneration } from '@/lib/generationTiming';
import { parseClientAction, upsertClientActionList } from '@/store/runtimePayloads';
import type { LumenMediaNode } from '@/types/canvas';

const receipt = {
  version: 2, version_id: 'v2', content: 'a'.repeat(64),
  origin: 'existing', evidence: '已附上画面', rendered: 1, draft: 2,
};
const raw = {
  action: 'present_deliverables', run_id: 'r', node_ids: ['n'],
  receipts: { n: receipt }, unavailable: ['缺失素材'],
};
function video(): LumenMediaNode {
  return { id: 'n', position: { x: 0, y: 0 }, type: 'mediaNode', data: {
    title: '车站', modality: 'video', prompt: '', executionMode: 'agent',
    timelineSpec: { revision: 2 },
    output: { url: 's.mp4', active_version: 2, active_version_id: 'v2',
      duration: 6, width: 854, height: 480, has_audio: false },
  } };
}

describe('delivery evidence', () => {
  it('retains delivery provenance in streamed and restored actions', () => {
    const act = parseClientAction(raw)!;
    expect(act.receipts?.n).toEqual(receipt);
    expect(act.unavailable).toEqual(['缺失素材']);
    expect(act.runId).toBe('r');
    expect(parseClientAction(JSON.parse(JSON.stringify(act)))).toEqual(act);
    expect(downloadReceipts(act, ['n'])).toEqual({ n: receipt.content });
    const note = deliveryFacts(video(), act.receipts?.n);
    expect(note).toContain('已有素材 · v2');
    expect(note).toContain('预览 r1 · 草稿 r2');
    expect(note).toContain('854×480 · 6.00s · 无音轨');
    expect(note).not.toMatch(/不达标|已通过/);
    const newer = parseClientAction({ ...raw, receipts: { n: { ...receipt, version: 3 } } })!;
    expect(upsertClientActionList([act], newer)).toEqual([newer]);
  });
  it('does not replace a historical result with a different live version or a newer draft', () => {
    const act = parseClientAction(raw)!;
    const node = video();
    expect(deliveryProblem(node, act)).toBe('');
    node.data.output!.active_version_id = 'v3';
    expect(deliveryProblem(node, act)).toContain('已切换版本');
    node.data.output!.active_version_id = 'v2';
    node.data.timelineSpec!.revision = 3;
    expect(deliveryProblem(node, act)).toContain('草稿已更新');
    node.data.output!.error = 'failed';
    expect(deliveryProblem(node, act)).toContain('失败');
  });
  it('keeps legacy cards readable and rejects incomplete versioned packs', () => {
    const legacy = parseClientAction({ action: 'present_deliverables', node_ids: ['n'] })!;
    expect(deliveryProblem(video(), legacy)).toBe('');
    expect(downloadReceipts(legacy, ['n'])).toBeUndefined();
    const invalid = parseClientAction({ ...raw, receipts: { n: { ...receipt, content: '' } } })!;
    expect(deliveryProblem(video(), invalid)).toContain('缺少');
    expect(() => downloadReceipts(invalid, ['n'])).toThrow('清单不完整');
    const node = video();
    node.data.output = { thumbnail_url: 'preview.png' };
    expect(deliveryProblem(node, legacy)).toContain('不可用');
  });
});

it('records the first meaningful feedback once without user content', () => {
  clearGenerationTimings();
  const submitted = performance.now();
  markGeneration('first-feedback', 'a');
  markGeneration('first-feedback', 'a');
  markGeneration('submit', 'a', undefined, undefined, submitted);
  markGeneration('first-feedback', 'b');
  expect(performance.getEntriesByName('lumen:first-feedback')).toHaveLength(2);
  expect(performance.getEntriesByName('lumen:submit')[0].startTime).toBe(submitted);
  clearGenerationTimings();
  expect(performance.getEntriesByName('lumen:first-feedback')).toHaveLength(0);
});

it('keeps separate packs with the same title and replaces all obsolete partial cards', () => {
  const action = (kind: string, ids: string[], label = '交付') =>
    parseClientAction({ action: kind, node_ids: ids, label })!;
  const pack = action('download_zip', ['a']);
  const other = action('download_zip', ['b']);
  expect(upsertClientActionList([pack], other)).toEqual([pack, other]);
  const a = action('present_deliverables', ['a']);
  const b = action('present_deliverables', ['b']);
  const special = action('present_deliverables', ['b'], '精选');
  const full = action('present_deliverables', ['a', 'b']);
  expect(upsertClientActionList([a, b, special, pack], full)).toEqual([full, special, pack]);
  const combined = action('compare_candidates', ['a', 'b'], '新标题');
  expect(upsertClientActionList([action('compare_candidates', ['a'])], combined)).toEqual([combined]);
});

it('detects changed text at the same version, live failures and newly created drafts', () => {
  const act = parseClientAction({ ...raw, receipts: { n: {
    ...receipt, draft: null, preview_checksum: 972556466,
  } } })!;
  const node = video();
  expect(deliveryProblem(node, parseClientAction({ ...raw, receipts: { n: { ...receipt, draft: null } } })!))
    .toContain('草稿已更新');
  node.data.modality = 'text';
  node.data.output!.text = '欢迎到站';
  expect(deliveryProblem(node, act)).toBe('');
  expect(deliveryProblem(node, act, 'failed')).toContain('失败');
  expect(deliveryProblem(node, act, 'generating')).toContain('生成中');
  node.data.output!.text = '欢迎出站';
  expect(deliveryProblem(node, act)).toContain('内容已变更');
  Object.assign(node.data.output!, { text: {} });
  expect(deliveryProblem(node, act)).toContain('不可用');
});
