// @vitest-environment jsdom
import { describe, expect, it, vi } from 'vitest';
import { agentSetupHint } from '@/lib/agentSetup';
import * as connectors from '@/api/mcpConnectors';
import { dispatchCommentsToAgent } from '@/lib/dispatchCommentToAgent';
import { generationChoices } from '@/config/agentPreferences';
import { datasetEmptyState } from '@/components/evals/datasetEmptyState';
import {
  aggregateChargeText,
  buildPricingBreakdownRows,
  chargeText,
} from '@/components/audit/auditFormat';
import { readLocation, rememberLocation } from '@/components/workspace/WorkspaceResume';
import {
  applySlashDirectorCommand,
  detectSlashCommandQuery,
  filterSlashCommands,
} from '@/components/common/SlashCommandMenu';
import { creationModality, shortcut } from '@/lib/canvasShortcuts';
import { findNodeText } from '@/lib/nodeSearch';
import { queueNodeWrites } from '@/store/canvasMutationQueue';
import { reviewPlan, waitForReviewWrites } from '@/lib/reviewPlan';
import { useCanvasStore } from '@/store/useCanvasStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import type { CanvasCommentItem, LumenNode } from '@/types/canvas';

function node(id: string, data: Record<string, unknown> = {}): LumenNode {
  return {
    id,
    type: 'mediaNode',
    position: { x: 0, y: 0 },
    data: { title: id, modality: 'audio', ...data },
  } as LumenNode;
}
const note = { id: 'mark', text: '晨光', x: 0, y: 0, author: 'a', created_at: '', node_id: 'a' };

it('keeps project and team IDs within one account and handles broken tab storage', () => {
  rememberLocation('alice', 'art', 'station');
  expect(readLocation('alice')).toEqual({ team: 'art', folder: 'station' });
  expect(readLocation('bob')).toEqual({ team: '', folder: '' });
  sessionStorage.setItem('lumen:workspace:alice', 'not-json');
  expect(readLocation('alice')).toEqual({ team: '', folder: '' });
});

describe('canvas search', () => {
  it('returns visible content with stable source priority and current cue time', () => {
    const nodes = [
      node('a', { timelineSpec: { subtitle: { cues: [null, { text: '晨光初现', start_sec: 4.25 }] } } }),
      node('b', { output: { transcript: '晨光初现' }, prompt: '晨光蓝' }),
      node('c', { output: { transcript: '晨光初现' } }),
      node('晨光', { output: { text: '晨光初现' } }),
      { ...node('d'), hidden: true },
    ];
    const hit = findNodeText(
      nodes,
      [note, { ...note, node_id: 'd' }, { ...note, node_id: 'deleted' }],
      ' 晨光 ',
    );
    expect([...hit.values()].map((x) => x.source)).toEqual(['subtitle', 'prompt', 'transcript', 'title']);
    expect(hit.get('a')?.seconds).toBe(4.25);
    expect([...findNodeText(nodes, [note], '晨光', true).keys()]).toEqual(['晨光']);
    expect(findNodeText(nodes, [], '光初现').size).toBe(4);
  });

  it('scopes comment replies to live nodes and ignores deleted subtitles and private metadata', () => {
    const comments = [{ ...note, replies: [{ text: 'platform Two' }] }] as CanvasCommentItem[];
    const nodes = [
      node('a', {
        timelineSpec: { tracks: [] },
        output: { subtitle_srt: 'obsolete', raw: { text: 'secret' } },
      }),
    ];
    expect(findNodeText(nodes, comments, 'PLATFORM two').get('a')?.source).toBe('comment');
    for (const term of ['obsolete', 'secret', ''])
      expect(findNodeText(nodes, comments, term).size).toBe(0);
    expect(findNodeText([], comments, '晨光').size).toBe(0);
  });
});

it('rechecks the exact comment scope, permissions and active generation mode before a delayed launch', () => {
  const options = { comments: [note], includeSelectedNodesWhenUnlinked: true };
  useCanvasStore.setState({
    activeCanvasId: 'cx',
    canEditActiveCanvas: true,
    canvasSettings: { comments: [note], generation_mode: 'smart' },
    nodes: [node('a'), { ...node('other'), selected: true }],
  });
  const first = reviewPlan(options);
  expect(first.valid).toBe(true);
  expect(first.targets).toEqual(['a']);
  useCanvasStore.setState({ nodes: [node('a', { output: { asset_id: 'new-asset' } })] });
  expect(reviewPlan(options).snapshot).not.toBe(first.snapshot);
  useCanvasStore.setState({ nodes: [node('a'), { ...node('other'), selected: true }] });
  useCanvasStore.setState({ canvasSettings: { comments: [note], generation_mode: 'auto' } });
  expect(reviewPlan(options).snapshot).not.toBe(first.snapshot);
  useCanvasStore.setState({ canvasSettings: { comments: [{ ...note, resolved: true }] } });
  expect(reviewPlan(options).valid).toBe(false);
  useCanvasStore.setState({
    canvasSettings: { comments: [note] },
    nodes: [{ ...node('a'), hidden: true }],
  });
  expect(reviewPlan(options).valid).toBe(false);
  const unlinked = { ...note, node_id: null };
  useCanvasStore.setState({
    canvasSettings: { comments: [unlinked] },
    nodes: [{ ...node('b'), selected: true }],
  });
  expect(reviewPlan({ ...options, comments: [unlinked] }).targets).toEqual(['b']);
  useCanvasStore.setState({ canEditActiveCanvas: false });
  expect(reviewPlan({ ...options, comments: [unlinked] }).valid).toBe(false);
});

it('does not send reviewed comments if generation permission changes while connector settings are saving', async () => {
  const original = useCanvasStore.getState();
  const runtime = useRuntimeStore.getState();
  let release!: () => void;
  const toggle = connectors.trackPendingMcpToggle(new Promise<void>((resolve) => { release = resolve; }));
  const waiting = vi.spyOn(connectors, 'awaitPendingMcpToggles');
  const send = vi.spyOn(globalThis, 'fetch').mockResolvedValue(
    Response.json({ run_id: 'unexpected', status: 'queued' }),
  );
  const remember = vi.spyOn(runtime, 'rememberPrompt');
  try {
    const options = { comments: [note], bypassByok: true };
    useCanvasStore.setState({
      activeCanvasId: 'review',
      canEditActiveCanvas: true,
      canvasSettings: { comments: [note], generation_mode: 'smart' },
      nodes: [node('a')],
    });
    const reviewed = reviewPlan(options).snapshot;
    const submission = dispatchCommentsToAgent({ ...options, reviewed });
    await vi.waitFor(() => expect(waiting).toHaveBeenCalledOnce());
    useCanvasStore.setState({ canvasSettings: { comments: [note], generation_mode: 'auto' } });
    release();
    expect(await submission).toEqual({ dispatched: false });
    expect(send).not.toHaveBeenCalled();
    expect(remember).not.toHaveBeenCalled();
  } finally {
    release();
    await toggle;
    vi.restoreAllMocks();
    useCanvasStore.setState(original, true);
    useRuntimeStore.setState(runtime, true);
  }
});

it('internal node navigation clears selected edges and does not select hidden nodes', () => {
  useCanvasStore.setState({
    nodes: [node('a'), { ...node('b'), hidden: true }],
    edges: [{ id: 'ab', source: 'a', target: 'b', selected: true }],
  });
  useCanvasStore.getState().applyCanvasDeepLinkParams('node=a');
  expect(useCanvasStore.getState().edges[0]?.selected).toBe(false);
  useCanvasStore.getState().applyCanvasDeepLinkParams('node=b');
  expect(useCanvasStore.getState().nodes.filter(n => n.selected).map(n => n.id)).toEqual(['a']);
});

it('blocks both node and whole-canvas submissions after a rejected save', async () => {
  const save = queueNodeWrites(['a'], async () => { throw Error('rejected'); }, () => {});
  await Promise.all([
    expect(waitForReviewWrites(['a'])).rejects.toThrow('rejected'),
    expect(waitForReviewWrites()).rejects.toThrow('rejected'),
    expect(waitForReviewWrites(['unrelated'])).resolves.toBeUndefined(),
  ]);
  await save;
});

it.each([
  ['配音', 'voice'],
  ['环境声', 'sound'],
  ['音频修剪', 'trim'],
  ['改图', 'edit'],
  ['SFX', 'sound'],
  ['音樂', 'music'],
])('finds a creation path for %s', (term, id) => {
  expect(filterSlashCommands(detectSlashCommandQuery('/' + term))[0]?.id).toBe(id);
});

it('keeps an unknown slash query intact and does not mistake a URL for a command', () => {
  expect(detectSlashCommandQuery('https://example.org/abc')).toBeNull();
  const [item] = filterSlashCommands(detectSlashCommandQuery('/NightTrain'));
  expect(item.id).toBe('chat');
  expect(item.template).toBe('NightTrain');
});

it('only opens the local trim tool with a single playable selection', () => {
  const trim = filterSlashCommands('trim')[0];
  const setText = vi.fn();
  const open = vi.spyOn(useRuntimeStore.getState(), 'openAudioStudio').mockImplementation(() => {});
  useCanvasStore.setState({ nodes: [{ ...node('a'), selected: true }] });
  applySlashDirectorCommand(trim, { setText });
  expect(open).not.toHaveBeenCalled();
  expect(setText).not.toHaveBeenCalled();
  useCanvasStore.setState({
    nodes: [{ ...node('a', { output: { url: 'sample.wav' } }), selected: true }],
  });
  applySlashDirectorCommand(trim, { setText });
  expect(open).toHaveBeenCalledWith('a', 'trim');
  open.mockRestore();
});

it('separates the audio shortcut from annotation and renders platform modifiers', () => {
  expect(['t', 'I', 's', 'V', 'A'].map(creationModality)).toEqual([
    'text',
    'image',
    'audio',
    'video',
    undefined,
  ]);
  expect(shortcut('Ctrl+Z / Ctrl+Shift+Z', 'MacIntel')).toBe('⌘+Z / ⌘+Shift+Z');
  expect(shortcut('Ctrl+Z', 'Win32')).toBe('Ctrl+Z');
  expect(shortcut('Cmd/Ctrl + K', 'Linux')).toBe('Ctrl + K');
});

it('does not rely on optimistic provider flags or a key for a different service', () => {
  const deepseek = 'deepseek:deepseek-flash';
  const ark = 'volcengine:doubao-seed-evolving';
  expect(agentSetupHint(deepseek)).toBeTruthy();
  expect(agentSetupHint(deepseek, { loaded: false, deepseekEnabled: true })).toBeTruthy();
  const status = { loaded: true, deepseekEnabled: true, arkEnabled: false };
  expect(agentSetupHint(deepseek, status)).toBe('');
  expect(agentSetupHint(ark, status)).toContain('Volcengine');
});

it('keeps generation policies identical across languages', () => {
  for (const locale of ['zh-CN', 'zh-TW', 'en']) {
    expect(generationChoices(locale).map((m) => m.value)).toEqual(['smart', 'manual', 'auto']);
  }
  expect(generationChoices('zh-CN').map((m) => m.label)).toEqual(['确认后生成', '只写参数', '自动生成']);
});

it('shows pending and unpriced charges as unsettled, while retaining a known zero', () => {
  for (const [status, basis] of [
    ['running', 'estimated'],
    ['failed', 'unknown'],
    ['success', 'pending'],
  ])
    expect(chargeText(0, status, basis)).toBe('—');
  expect(aggregateChargeText(0, true)).toBe('—');
  expect(aggregateChargeText(1.25, true)).toContain('1.25');
  expect(aggregateChargeText(0, false)).toContain('¥0');
  const rows = buildPricingBreakdownRows({
    status: 'failed',
    cost_basis: 'unknown',
    pricing_detail: { meter: 'unknown' },
    id: 'unknown-fee',
    started_at: '2026-12-01T10:00:00Z',
    category: 'agent_chat',
    key_source: 'byok',
    provider: 'example',
    model_id: 'unpriced',
    input_tokens: 0,
    cache_read_tokens: 0,
    output_tokens: 0,
    billing_tokens: 0,
    media_count: 0,
    cost_cny: 0,
    can_view_client_ip: false,
    related_logs: [],
  });
  expect(rows[0].value).toContain('未知');
  expect(rows[0].value).not.toContain('¥0');
  expect(chargeText(1.25, 'running', 'exact_usage')).toContain('1.25');
  expect(chargeText(0, 'success', 'zero')).toMatch(/0/);
});

it('distinguishes missing baseline, empty production feedback and filtered-out records', () => {
  expect(datasetEmptyState(0, '', '', '').description).toContain('YAML');
  expect(datasetEmptyState(25, 'prod_regression', '', '').description).toContain('用量审计');
  expect(datasetEmptyState(0, '', 'prod_audit', '').description).not.toContain('YAML');
  const filtered = datasetEmptyState(37, '', '', 'absent');
  expect(filtered.reset).toContain('37');
  expect(filtered.title).toBe('没有匹配的评测用例');
  expect(filtered.reset).toContain('清除筛选');
  expect(filtered.description).toBeUndefined();
  expect(datasetEmptyState(37, 'smoke', '', '').description).toBeUndefined();
});
