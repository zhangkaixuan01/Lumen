import { create, type StoreApi, type UseBoundStore } from 'zustand';
import { getOrCreateDevSingleton } from '@/store/devSingleton';
import type { AgentClientAction, AgentStepItem } from '@/types/canvas';

/**
 * Isolated high-frequency chat streaming store (`FE-A-P0-1`).
 * Owns `streamingByThread` and hot SSE token delta updates so 6–20Hz token deltas
 * never scan or wake up canvas-wide `useRuntimeStore` subscribers.
 */

export interface ThreadStreamState {
  runId: string;
  thinking: string;
  text: string;
  steps: AgentStepItem[];
  startedAt: number;
  suggestions?: string[];
  clientActions?: AgentClientAction[];
  waitingGeneration?: { pendingTaskIds: string[]; titles: string[] } | null;
}

export type StreamingThreadState = ThreadStreamState;

const terminatedRunIds = getOrCreateDevSingleton(
  'useChatStreamStore:terminatedRunIds',
  () => new Set<string>(),
);

export function markRunTerminated(runId: string | null | undefined): void {
  if (!runId || runId === 'pending') return;
  terminatedRunIds.add(runId);
  if (terminatedRunIds.size > 300) {
    const oldest = terminatedRunIds.values().next().value;
    if (oldest) terminatedRunIds.delete(oldest);
  }
}

export function unmarkRunTerminated(runId: string | null | undefined): void {
  if (!runId || runId === 'pending') return;
  terminatedRunIds.delete(runId);
}

export function isRunTerminated(runId: string | null | undefined): boolean {
  if (!runId || runId === 'pending') return false;
  return terminatedRunIds.has(runId);
}

export function clearTerminatedRunIds(): void {
  terminatedRunIds.clear();
}

interface ChatStreamStoreState {
  streamingByThread: Record<string, ThreadStreamState>;

  setThreadStreaming: (threadId: string, stream: ThreadStreamState | null) => void;
  replaceAllStreaming: (next: Record<string, ThreadStreamState>) => void;
  appendStreamingThinking: (threadId: string, runId: string, delta: string) => void;
  appendStreamingText: (
    threadId: string,
    runId: string,
    delta: string,
    newSegment?: boolean,
  ) => void;
  appendStreamingDeltas: (
    threadId: string,
    runId: string,
    patch: { thinking?: string; text?: string; newSegment?: boolean },
  ) => void;
  resetStreamingStep: (
    threadId: string,
    runId: string,
    textLen?: number,
    thinkingLen?: number,
  ) => void;
  upsertStreamingStep: (threadId: string, runId: string, step: AgentStepItem) => void;
  setStreamingWaitingGeneration: (
    threadId: string,
    runId: string,
    info: { pendingTaskIds: string[]; titles: string[] } | null,
  ) => void;
  clearThreadStreaming: (threadId?: string, expectedRunId?: string) => void;
  clearAllStreaming: () => void;
}

export const useChatStreamStore: UseBoundStore<StoreApi<ChatStreamStoreState>> =
  getOrCreateDevSingleton('useChatStreamStore', () =>
    create<ChatStreamStoreState>()((set) => ({
  streamingByThread: {},

  setThreadStreaming: (threadId, stream) =>
    set((state) => {
      if (!threadId) return state;
      if (stream === null) {
        if (!(threadId in state.streamingByThread)) return state;
        const next = { ...state.streamingByThread };
        delete next[threadId];
        return { streamingByThread: next };
      }
      return {
        streamingByThread: {
          ...state.streamingByThread,
          [threadId]: stream,
        },
      };
    }),

  replaceAllStreaming: (next) =>
    set((state) => {
      const prevKeys = Object.keys(state.streamingByThread);
      const nextKeys = Object.keys(next);
      if (
        prevKeys.length === nextKeys.length &&
        nextKeys.every((k) => state.streamingByThread[k] === next[k])
      ) {
        return state;
      }
      return { streamingByThread: next };
    }),

  appendStreamingThinking: (threadId, runId, delta) =>
    set((state) => {
      if (!threadId || !delta || isRunTerminated(runId)) return state;
      const prev = state.streamingByThread[threadId];
      const base: ThreadStreamState =
        prev && (!runId || prev.runId === runId || prev.runId === 'pending')
          ? prev
          : {
              runId: runId || prev?.runId || '',
              thinking: '',
              text: '',
              steps: [],
              startedAt: Date.now(),
              waitingGeneration: null,
            };
      return {
        streamingByThread: {
          ...state.streamingByThread,
          [threadId]: {
            ...base,
            runId: runId && runId !== 'pending' ? runId : base.runId,
            thinking: base.thinking + delta,
            waitingGeneration: null,
          },
        },
      };
    }),

  appendStreamingText: (threadId, runId, delta, newSegment = false) =>
    set((state) => {
      if (!threadId || (!delta && !newSegment) || isRunTerminated(runId)) return state;
      const prev = state.streamingByThread[threadId];
      const base: ThreadStreamState =
        prev && (!runId || prev.runId === runId || prev.runId === 'pending')
          ? prev
          : {
              runId: runId || prev?.runId || '',
              thinking: '',
              text: '',
              steps: [],
              startedAt: Date.now(),
              waitingGeneration: null,
            };
      const sep = newSegment && base.text.length > 0 && !base.text.endsWith('\n\n') ? '\n\n' : '';
      return {
        streamingByThread: {
          ...state.streamingByThread,
          [threadId]: {
            ...base,
            runId: runId && runId !== 'pending' ? runId : base.runId,
            text: base.text + sep + delta,
            waitingGeneration: null,
          },
        },
      };
    }),

  appendStreamingDeltas: (threadId, runId, patch) =>
    set((state) => {
      if (!threadId || isRunTerminated(runId)) return state;
      const hasThinking = Boolean(patch.thinking);
      const hasText = Boolean(patch.text) || Boolean(patch.newSegment);
      if (!hasThinking && !hasText) return state;
      const prev = state.streamingByThread[threadId];
      const base: ThreadStreamState =
        prev && (!runId || prev.runId === runId || prev.runId === 'pending')
          ? prev
          : {
              runId: runId || prev?.runId || '',
              thinking: '',
              text: '',
              steps: [],
              startedAt: Date.now(),
              waitingGeneration: null,
            };
      const sep =
        patch.newSegment && base.text.length > 0 && !base.text.endsWith('\n\n') ? '\n\n' : '';
      return {
        streamingByThread: {
          ...state.streamingByThread,
          [threadId]: {
            ...base,
            runId: runId && runId !== 'pending' ? runId : base.runId,
            thinking: hasThinking ? base.thinking + (patch.thinking ?? '') : base.thinking,
            text: hasText ? base.text + sep + (patch.text ?? '') : base.text,
            waitingGeneration: null,
          },
        },
      };
    }),

  resetStreamingStep: (threadId, runId, textLen, thinkingLen) =>
    set((state) => {
      if (!threadId || isRunTerminated(runId)) return state;
      const prev = state.streamingByThread[threadId];
      if (!prev) return state;
      if (runId && prev.runId && prev.runId !== 'pending' && prev.runId !== runId) {
        return state;
      }
      const nextText =
        typeof textLen === 'number' && Number.isFinite(textLen)
          ? Array.from(prev.text).slice(0, Math.max(0, textLen)).join('')
          : prev.text;
      const nextThinking =
        typeof thinkingLen === 'number' && Number.isFinite(thinkingLen)
          ? Array.from(prev.thinking).slice(0, Math.max(0, thinkingLen)).join('')
          : prev.thinking;
      if (nextText === prev.text && nextThinking === prev.thinking) return state;
      return {
        streamingByThread: {
          ...state.streamingByThread,
          [threadId]: {
            ...prev,
            text: nextText,
            thinking: nextThinking,
          },
        },
      };
    }),

  upsertStreamingStep: (threadId, runId, stepItem) =>
    set((state) => {
      if (!threadId || isRunTerminated(runId)) return state;
      const prev = state.streamingByThread[threadId];
      const base: ThreadStreamState =
        prev && (!runId || prev.runId === runId || prev.runId === 'pending')
          ? prev
          : {
              runId: runId || prev?.runId || '',
              thinking: '',
              text: '',
              steps: [],
              startedAt: Date.now(),
              waitingGeneration: null,
            };
      const idx = base.steps.findIndex((s) => s.step === stepItem.step);
      let nextSteps: AgentStepItem[];
      if (idx >= 0) {
        nextSteps = base.steps.map((s, i) =>
          i === idx
            ? {
                ...s,
                ...stepItem,
                nodeIds: stepItem.nodeIds.length > 0 ? stepItem.nodeIds : s.nodeIds,
              }
            : s,
        );
      } else {
        const finalizedPrev = base.steps.map((s) =>
          s.status === 'running' && s.step < stepItem.step
            ? { ...s, status: 'done' as const }
            : s,
        );
        nextSteps = [...finalizedPrev, stepItem];
      }
      return {
        streamingByThread: {
          ...state.streamingByThread,
          [threadId]: {
            ...base,
            runId: runId && runId !== 'pending' ? runId : base.runId,
            steps: nextSteps,
            waitingGeneration: null,
          },
        },
      };
    }),

  setStreamingWaitingGeneration: (threadId, runId, info) =>
    set((state) => {
      if (!threadId || isRunTerminated(runId)) return state;
      const prev = state.streamingByThread[threadId];
      if (prev && runId && prev.runId && prev.runId !== 'pending' && prev.runId !== runId) {
        return state;
      }
      if (!prev && !info) return state;
      const base: ThreadStreamState = prev ?? {
        runId,
        thinking: '',
        text: '',
        steps: [],
        startedAt: Date.now(),
      };
      return {
        streamingByThread: {
          ...state.streamingByThread,
          [threadId]: {
            ...base,
            runId: runId && runId !== 'pending' ? runId : base.runId,
            waitingGeneration: info,
          },
        },
      };
    }),

  clearThreadStreaming: (threadId, expectedRunId) =>
    set((state) => {
      if (!threadId) {
        if (Object.keys(state.streamingByThread).length === 0) return state;
        return { streamingByThread: {} };
      }
      const prev = state.streamingByThread[threadId];
      if (!prev) return state;
      if (expectedRunId) {
        const matches =
          !prev.runId ||
          prev.runId === expectedRunId ||
          (prev.runId === 'pending' && !isRunTerminated(expectedRunId));
        if (!matches) return state;
      }
      const next = { ...state.streamingByThread };
      delete next[threadId];
      return { streamingByThread: next };
    }),

  clearAllStreaming: () =>
    set((state) => {
      if (Object.keys(state.streamingByThread).length === 0) return state;
      return { streamingByThread: {} };
    }),
    })),
  );
