// @vitest-environment jsdom
import { act, createElement } from 'react';
import { createRoot } from 'react-dom/client';
import { InlineWaitingApprovalBanner } from '@/components/chat/ApprovalCards';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import { useCanvasStore } from '@/store/useCanvasStore';
import { renderToStaticMarkup } from 'react-dom/server';
import { expect, it, vi } from 'vitest';
import { ApprovalContent, approvalPrompt, videoEstimateHint } from '@/components/chat/ApprovalContent';
import { buildChangesetSummaryParts, formatCostCny, generationOutcomeParts } from '@/components/chat/chatHelpers';
import { estimateGenerationCostCny, isSpokenAudioRequest, shouldResetPresetVoice } from '@/config/models';
import { parseGenerationOutcomes, parseServerThreadMessage, type RawServerThreadMessage } from '@/store/runtimePayloads';

const seed = 'volcengine:seed-audio-1.0';
const newer = 'volcengine:doubao-seed-audio-1-5-261128';
const title = '潮汐·来信';
const script = '寄给明天：愿你醒来，还听得见海。';

it('shows the current spoken text verbatim, flagging blanks and the title-only sample', () => {
  const task = { id: 't', title, status: 'pending' as const, progress: 0, instruction: title };
  const preview = (model: string, draft?: string) => renderToStaticMarkup(createElement(ApprovalContent, {
    model, title, prompt: approvalPrompt(task, {}, draft), purpose: 'voice', isVideo: false,
  }));
  expect(preview(seed)).toContain('内容与节点标题相同');
  expect(preview(seed, '')).toContain('未填写');
  expect(approvalPrompt(task, { purpose: 'voice' }, '参考 @音频1 的音色，以自然温和的语气说：“' + script + '”', seed)).toBe(script);
  expect(approvalPrompt(task, { purpose: 'music' }, '参考 @音频1 的音色，以自然温和的语气说：“' + script + '”', seed)).toBe('参考 @音频1 的音色，以自然温和的语气说：“' + script + '”');
  expect(preview(seed, script)).toContain('朗读原文 · 16 字符');
  expect(preview(seed, script)).toContain(script);
  expect(preview(newer, script)).toContain('生成提示词');
  expect(preview('minimax:speech-2.8-turbo', script)).toContain('朗读原文');
});

it('does not reuse model-specific speakers across Seed voice generations', () => {
  expect(shouldResetPresetVoice('zh_female_vv_moon_bigtts', seed, newer)).toBe(true);
  expect(shouldResetPresetVoice('zh_female_vv_moon_bigtts', seed, seed)).toBe(false);
  expect(shouldResetPresetVoice('zh_female_warm', seed, newer)).toBe(false);
  expect(shouldResetPresetVoice('zh_female_vv_uranus_bigtts', newer, seed)).toBe(false);
  expect(shouldResetPresetVoice('zh_female_warm', seed, 'minimax:speech-2.8-turbo')).toBe(true);
});

it('does not derive success counts from actions retained for undo, including old messages', () => {
  const msg = parseServerThreadMessage({
    id: 'm', thread_id: 'th', sender_role: 'assistant', content: '两次配音都失败了',
    created_at: new Date().toISOString(), metadata_json: {
      changeset_summary: { created: 1, updated: 4, generated: 2, total: 7 },
      generation_outcomes: { failed: 2, cancelled: 1 }, cost_basis: 'exact_usage',
    },
  } as RawServerThreadMessage);
  expect(msg.costBasis).toBe('exact_usage');
  expect(generationOutcomeParts(msg.generationOutcomes)).toEqual(['生成失败 2', '取消 1']);
  expect(buildChangesetSummaryParts(msg.changesetSummary, true)).toEqual(['新建 1', '修改 4']);
  expect(buildChangesetSummaryParts(msg.changesetSummary)).toContain('生成请求 2');
  expect(parseGenerationOutcomes({ failed: -1, completed: '1' })).toBeUndefined();
});

it('keeps the precision of the approval estimate without hiding tiny costs', () => {
  expect([0, 0.000001, 0.0116, 0.12, 1.43671, 2.5].map(formatCostCny))
    .toEqual(['0.00', '<0.0001', '0.0116', '0.12', '1.4367', '2.50']);
});

it('uses the linked reference when warning about uncertain video costs', () => {
  const model = 'volcengine:doubao-seedance-2-5-flash';
  const params = { duration: -1, resolution: '480p', video_input: true };
  expect(videoEstimateHint(model, params)).toContain('参考视频时长未知');
  expect(videoEstimateHint(model, { ...params, reference_video_duration: 3 })).toMatch(/自动时长.*¥[0-9.]+–¥[0-9.]+/);
  expect(videoEstimateHint(model, { duration: 4 })).toContain('当前规格');
  expect(videoEstimateHint(model, { duration: 4, video_input: 'false' })).toContain('当前规格');
});

it('allows non-spoken modes to omit their spoken script even with stale voice metadata', () => {
  for (const kind of ['dubbing', 'separate', 'split', 'translate_dub']) {
    expect(isSpokenAudioRequest(newer, { purpose: 'voice', audio_task_type: kind })).toBe(false);
  }
  expect(isSpokenAudioRequest('minimax:music-3.0', { is_instrumental: true })).toBe(false);
  expect(isSpokenAudioRequest(seed, { purpose: 'song' })).toBe(false);
  expect(isSpokenAudioRequest(newer, { purpose: 'voice', audio_task_type: 'generate' })).toBe(true);
});

it('recomputes the no-reference rate when the final video source edge is removed', () => {
  const original = useCanvasStore.getState();
  const host = document.createElement('div');
  const root = createRoot(host);
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const model = 'volcengine:doubao-seedance-2-5-flash';
  const params = { duration: 4, resolution: '480p' };
  const withSource = estimateGenerationCostCny('video', model, {
    ...params, video_input: true, reference_video_duration: 6,
  });
  try {
    useCanvasStore.setState({
      graphMetaVersion: original.graphMetaVersion + 1,
      nodes: ['src', 'n'].map(id => ({
        id, type: 'mediaNode' as const, position: { x: 0, y: 0 },
        data: { title, model, prompt: '推近', modality: 'video' as const, executionMode: 'agent' as const,
          output: id === 'src' ? { duration: 6 } : undefined },
      })),
      edges: [{ id: 'edge', source: 'src', target: 'n' }],
    });
    act(() => root.render(createElement(InlineWaitingApprovalBanner, {
      runId: 'r', approvingRunId: null, rejectingRunId: null, onApprove: vi.fn(), onReject: vi.fn(),
      tasks: [{ id: 't', title, targetNodeId: 'n', runId: 'r', awaitingApproval: true, status: 'pending',
        progress: 0, modality: 'video', modelSpec: model, params, estimatedCny: withSource }],
    })));
    expect(host.textContent).toContain('¥' + formatCostCny(withSource));
    act(() => useCanvasStore.setState({ edges: [] }));
    expect(host.textContent).toContain('¥1.4367');
    expect(host.textContent).not.toContain('¥' + formatCostCny(withSource));
  } finally {
    act(() => root.unmount());
    useCanvasStore.setState(original, true);
    vi.unstubAllGlobals();
  }
});

it('explains silent-video conflicts even while unchecked and updates on disconnect', () => {
  const original = useCanvasStore.getState();
  const runtime = useRuntimeStore.getState();
  const host = document.createElement('div');
  const root = createRoot(host);
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const model = 'volcengine:doubao-seedance-2-5-flash';
  const params = { duration: 4, resolution: '480p', generate_audio: false };
  try {
    useCanvasStore.setState({
      graphMetaVersion: original.graphMetaVersion + 1,
      nodes: [
        { id: 'a', type: 'mediaNode', position: { x: 0, y: 0 },
          data: { title: '节拍', modality: 'audio', prompt: '', executionMode: 'agent' } },
        { id: 'v', type: 'mediaNode', position: { x: 300, y: 0 },
          data: { title, modality: 'video', model, params, prompt: '推近', executionMode: 'agent' } },
      ],
      edges: [{ id: 'audio-ref', source: 'a', target: 'v' }],
    });
    act(() => root.render(createElement(InlineWaitingApprovalBanner, {
      runId: 'silent', approvingRunId: null, rejectingRunId: null, onApprove: vi.fn(), onReject: vi.fn(),
      tasks: [{ id: 'clip', title, targetNodeId: 'v', runId: 'silent', awaitingApproval: true, status: 'pending',
        progress: 0, modality: 'video', modelSpec: model, params, estimatedCny: 1 }],
    })));
    const toggle = () => act(() => host.querySelector<HTMLElement>('[role=checkbox]')!.click());
    expect(host.textContent).toContain('请在节点核对声音开关和音频参考');
    toggle();
    expect(host.textContent).toContain('请核对声音设置');
    expect(host.textContent).not.toContain('请在节点核对声音开关和音频参考');
    toggle();
    expect(host.textContent).toContain('请在节点核对声音开关和音频参考');
    act(() => useCanvasStore.setState({ edges: [] }));
    expect(host.textContent).toContain('无声');
    expect(host.textContent).not.toContain('请核对声音设置');
    expect(host.textContent).not.toContain('请在节点核对声音开关和音频参考');
  } finally {
    act(() => root.unmount());
    useRuntimeStore.setState(runtime, true);
    useCanvasStore.setState(original, true);
    vi.unstubAllGlobals();
  }
});

it.each(['minimax:speech-2.8-turbo', newer, seed])('blocks an explicitly cleared voice draft until it is edited (%s)', (model) => {
  const original = useCanvasStore.getState();
  const host = document.createElement('div');
  const root = createRoot(host);
  const onApprove = vi.fn();
  const runtime = useRuntimeStore.getState();
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const tasks = [{
    id: 't', title, targetNodeId: 'n', runId: 'r', awaitingApproval: true,
    status: 'pending' as const, progress: 0, modality: 'audio', modelSpec: model,
    params: { purpose: 'voice', text: '上次台词' }, estimatedCny: 1,
  }];
  const update = (prompt: string) => act(() => useCanvasStore.setState((s) => ({
    graphMetaVersion: s.graphMetaVersion + 1,
    nodes: [{ id: 'n', type: 'mediaNode', position: { x: 0, y: 0 },
      data: { title, model, prompt, modality: 'audio', executionMode: 'agent' } }],
  })));
  const approve = () => Array.from(host.querySelectorAll('button'))
    .find(btn => btn.textContent?.includes('批准所选'))!;
  try {
    update('');
    act(() => root.render(createElement(InlineWaitingApprovalBanner, {
      runId: 'r', approvingRunId: null, rejectingRunId: null, tasks, onApprove, onReject: vi.fn(),
    })));
    expect(host.textContent).toContain('未填写朗读内容');
    expect(host.textContent).not.toContain('上次台词');
    expect(approve().disabled).toBe(true);
    if (model === 'minimax:speech-2.8-turbo') {
      expect(isSpokenAudioRequest(model, { purpose: 'music' })).toBe(true);
    }
    const limit = model === seed ? 3000 : 10000;
    update('𠀀'.repeat(limit + 1));
    expect(host.textContent).toContain(model === newer ? '单次输入最多 10000 字符' : '单次朗读最多 ' + limit + ' 字符');
    expect(approve().disabled).toBe(true);
    update('𠀀'.repeat(limit));
    expect(approve().disabled).toBe(false);
    update(script);
    expect(host.textContent).toContain(script);
    if (model === 'minimax:speech-2.8-turbo') expect(approve().textContent).toContain('¥0.0116');
    expect(approve().disabled).toBe(false);
    act(() => approve().click());
    expect(onApprove).not.toHaveBeenCalled();
    expect(useRuntimeStore.getState().settingsModel).toBe(model);
    act(() => {
      runtime.setProviderStatus({ loaded: true, arkEnabled: model === newer,
        speechEnabled: model === seed, minimaxEnabled: model.startsWith('minimax:') });
      runtime.openSettingsModal(false);
    });
    expect(onApprove).not.toHaveBeenCalled();
    act(() => approve().click());
    expect(onApprove).toHaveBeenCalledTimes(1);
    expect(onApprove).toHaveBeenCalledWith('r', expect.objectContaining({ approvedTaskIds: ['t'] }));
  } finally {
    act(() => root.unmount());
    useRuntimeStore.setState(runtime, true);
    useCanvasStore.setState(original, true);
    vi.unstubAllGlobals();
  }
});

it('counts one settled cost per run and excludes unrelated later messages', async () => {
  const { recordedSpend } = await import('@/components/chat/chatHelpers');
  const message = (id: string, runId: string, costCny: number) => ({
    id, runId, costCny, content: '', createdAt: '', role: 'assistant' as const,
  });
  const list = [message('m1','a',0.8), message('m2','a',1), message('m3','b',0.003), message('m4','c',4)];
  expect(recordedSpend(list, list[1])).toBeNull();
  expect(recordedSpend(list, list[2])).toEqual({ count: 2, total: 1.003 });
  expect(recordedSpend(list, message('m1','other',5))).toBeNull();
});
