// @vitest-environment jsdom
import { act, createElement } from 'react';
import { createRoot } from 'react-dom/client';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { EvalMembershipCases } from '@/components/evals/EvalMembershipCases';
import { EvalCompareDrawer } from '@/components/evals/EvalCompareDrawer';

const api = vi.hoisted(() => ({ fetchEvalCaseTrialsApi: vi.fn(), saveEvalHumanReviewApi: vi.fn() }));
vi.mock('@/api/adminEvals', () => api);
vi.mock('@/store/useAuthStore', () => ({ useAuthStore: () => 'me' }));
vi.mock('@/store/useRuntimeStore', () => ({ useRuntimeStore: () => () => {} }));

const comparison = {
  baseline_run_id: 'a', candidate_run_id: 'b',
  removed_cases: ['left-only'], added_cases: ['right-only'],
};
const rootElement = document.createElement('div');
let root: ReturnType<typeof createRoot>;
function button(text: string) {
  const target = [...document.querySelectorAll('button')].find((node) => node.textContent?.trim() === text);
  if (!target) throw new Error(`Missing button ${text}`);
  return target;
}
const note = () => document.querySelector<HTMLInputElement>('input[placeholder*="补充复核备注"]')!;

beforeEach(() => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  document.body.appendChild(rootElement);
  root = createRoot(rootElement);
  const reviews = new Map();
  api.fetchEvalCaseTrialsApi.mockImplementation(async (runId: string, key: string) => {
    const owned = reviews.get(runId) ?? {
      id: 'review', reviewer_user_id: 'me', case_key: key, baseline_run_id: null,
      candidate_run_id: runId, right_trial_id: runId + '2', human_score: 4, verdict: 'note', notes: '我的备注',
    };
    return {
      case_key: key, run_id: runId, case_meta: { title: '批次快照标题' },
      trials: [1, 2].map((trial_index) => ({
        id: runId + trial_index, trial_index, status: 'completed', code_passed: true, overall_passed: true,
        code_assertions: [], judge_status: 'skipped', judge_score: null, ttft_ms: null,
      })),
      reviews: [
        { ...owned, reviewer_user_id: 'another', notes: '其他人' },
        { ...owned, baseline_run_id: 'other', notes: '其他批次对比' },
        owned,
      ],
    };
  });
  api.saveEvalHumanReviewApi.mockImplementation(async (payload) => {
    const saved = { ...payload, reviewer_user_id: 'me', id: 'review' };
    reviews.set(payload.candidate_run_id, saved);
    return saved;
  });
});

afterEach(() => {
  act(() => root.unmount());
  rootElement.remove();
  vi.clearAllMocks();
  vi.unstubAllGlobals();
});

it.each([['left-only', 'a'], ['right-only', 'b']])(
  'loads, saves and reopens only the owning run for %s',
  async (key, owner) => {
    await act(async () => root.render(createElement(EvalMembershipCases, { comparison })));
    await act(async () => button(key).click());
    expect(api.fetchEvalCaseTrialsApi).toHaveBeenCalledTimes(1);
    expect(api.fetchEvalCaseTrialsApi).toHaveBeenCalledWith(owner, key, expect.anything());
    expect(document.body.textContent).toContain('批次快照标题');
    expect(note().value).toBe('我的备注');
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(note(), '新备注');
      note().dispatchEvent(new Event('input', { bubbles: true }));
    });
    await act(async () => button('保存复核').click());
    expect(api.saveEvalHumanReviewApi).toHaveBeenCalledWith({
      case_key: key, candidate_run_id: owner, baseline_run_id: null, left_trial_id: null,
      right_trial_id: owner + '2', notes: '新备注', human_score: 4, verdict: 'note',
    });
    await act(async () => document.querySelector<HTMLButtonElement>('[aria-label="关闭对比抽屉"]')!.click());
    await act(async () => button(key).click());
    expect(note().value).toBe('新备注');
  },
);

it('keeps shared cases paired, with both trial identifiers', async () => {
  await act(async () => root.render(createElement(EvalCompareDrawer, {
    open: true, caseKey: 'shared', baselineRunId: 'a', candidateRunId: 'b',
    baselineRunLabel: 'A', candidateRunLabel: 'B', onClose: vi.fn(),
  })));
  expect(api.fetchEvalCaseTrialsApi).toHaveBeenCalledTimes(2);
  await act(async () => button('保存复核').click());
  expect(api.saveEvalHumanReviewApi).toHaveBeenCalledWith(expect.objectContaining({
    case_key: 'shared', baseline_run_id: 'a', candidate_run_id: 'b', left_trial_id: 'a1', right_trial_id: 'b1',
  }));
});

it('restores the reviewer’s exact trial pair without borrowing a single-run verdict', async () => {
  const pair = {
    id: 'pair', reviewer_user_id: 'me', case_key: 'shared', baseline_run_id: 'a', candidate_run_id: 'b',
    left_trial_id: 'a2', right_trial_id: 'b2', human_score: 3, verdict: 'left_better', notes: '第二轮',
  };
  const original = api.fetchEvalCaseTrialsApi.getMockImplementation()!;
  api.fetchEvalCaseTrialsApi.mockImplementation(async (...args) => {
    const res = await original(...args);
    return { ...res, reviews: [...res.reviews, { ...pair, reviewer_user_id: 'other', notes: '其他人' }, pair] };
  });
  await act(async () => root.render(createElement(EvalCompareDrawer, {
    open: true, caseKey: 'shared', baselineRunId: 'a', candidateRunId: 'b',
    baselineRunLabel: 'A', candidateRunLabel: 'B', onClose: vi.fn(),
  })));
  expect(note().value).toBe('第二轮');
  await act(async () => button('保存复核').click());
  expect(api.saveEvalHumanReviewApi).toHaveBeenCalledWith(expect.objectContaining({
    left_trial_id: 'a2', right_trial_id: 'b2', notes: '第二轮', human_score: 3, verdict: 'left_better',
  }));
});

it('blocks saving if trial loading fails on one side', async () => {
  api.fetchEvalCaseTrialsApi.mockRejectedValueOnce(new Error('offline'));
  await act(async () => root.render(createElement(EvalCompareDrawer, {
    open: true, caseKey: 'shared', baselineRunId: 'a', candidateRunId: 'b',
    baselineRunLabel: 'A', candidateRunLabel: 'B', onClose: vi.fn(),
  })));
  expect(note().disabled).toBe(true);
  await act(async () => button('保存复核').click());
  expect(api.saveEvalHumanReviewApi).not.toHaveBeenCalled();
});
