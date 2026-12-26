interface DeltaSink {
  isCurrent(threadId: string, runId: string): boolean;
  append(threadId: string, runId: string, patch: {
    thinking?: string; text?: string; newSegment?: boolean;
  }): void;
  wake(threadId: string, runId: string, currentUser: boolean): void;
}

export function createThreadDeltas(sink: DeltaSink) {
  let disposed = false;
  interface BufferedThreadDelta {
    runId: string;
    thinking: string;
    text: string;
    leadingNewSegment: boolean;
    hasTextUpdate: boolean;
    wakeUpCurrentUser: boolean;
  }
  const deltaBufferByThread = new Map<string, BufferedThreadDelta>();
  let deltaFlushTimer: number | null = null;
  let deltaFlushRaf: number | null = null;

  const cancelScheduledDeltaFlush = () => {
    if (typeof window === 'undefined') return;
    if (deltaFlushTimer !== null) {
      window.clearTimeout(deltaFlushTimer);
      deltaFlushTimer = null;
    }
    if (deltaFlushRaf !== null) {
      window.cancelAnimationFrame(deltaFlushRaf);
      deltaFlushRaf = null;
    }
  };

  const flushBufferedDeltas = (targetThreadId?: string, expectedRunId?: string) => {
    if (!targetThreadId) {
      cancelScheduledDeltaFlush();
    }
    if (deltaBufferByThread.size === 0) return;

    const keysToFlush = targetThreadId
      ? deltaBufferByThread.has(targetThreadId)
        ? [targetThreadId]
        : []
      : Array.from(deltaBufferByThread.keys());
    if (keysToFlush.length === 0) return;

    for (const tid of keysToFlush) {
      const buf = deltaBufferByThread.get(tid);
      if (!buf) continue;
      if (
        expectedRunId &&
        buf.runId &&
        buf.runId !== 'pending' &&
        buf.runId !== expectedRunId
      ) {
        continue;
      }
      deltaBufferByThread.delete(tid);
      if (disposed || !sink.isCurrent(tid, buf.runId)) continue;
      if (buf.thinking || buf.hasTextUpdate) {
        sink.append(tid, buf.runId, {
          ...(buf.thinking ? { thinking: buf.thinking } : {}),
          ...(buf.hasTextUpdate
            ? { text: buf.text, newSegment: buf.leadingNewSegment }
            : {}),
        });
      }
      if (!disposed && sink.isCurrent(tid, buf.runId)) {
        sink.wake(tid, buf.runId, buf.wakeUpCurrentUser);
      }
    }

    if (deltaBufferByThread.size === 0) {
      cancelScheduledDeltaFlush();
    }
  };

  const scheduleDeltaFlush = () => {
    if (typeof window === 'undefined') {
      flushBufferedDeltas();
      return;
    }
    if (deltaFlushTimer !== null || deltaFlushRaf !== null) return;
    deltaFlushTimer = window.setTimeout(() => {
      deltaFlushTimer = null;
      if (typeof document !== 'undefined' && document.hidden) {
        flushBufferedDeltas();
        return;
      }
      deltaFlushRaf = window.requestAnimationFrame(() => {
        deltaFlushRaf = null;
        flushBufferedDeltas();
      });
    }, 40);
  };

  const queueStreamingDelta = (
    threadId: string,
    runId: string,
    opts: {
      thinkingDelta?: string;
      textDelta?: string;
      newSegment?: boolean;
      isCurrentUser: boolean;
    },
  ) => {
    if (disposed || !sink.isCurrent(threadId, runId)) return;
    if (!threadId) {
      sink.wake(threadId, runId, opts.isCurrentUser);
      return;
    }
    let buf = deltaBufferByThread.get(threadId);
    if (buf) {
      const runSwitched =
        Boolean(runId) &&
        runId !== 'pending' &&
        Boolean(buf.runId) &&
        buf.runId !== 'pending' &&
        buf.runId !== runId;
      if (runSwitched) {
        flushBufferedDeltas(threadId);
        buf = undefined;
      }
    }
    if (!buf) {
      buf = {
        runId,
        thinking: '',
        text: '',
        leadingNewSegment: false,
        hasTextUpdate: false,
        wakeUpCurrentUser: opts.isCurrentUser,
      };
      deltaBufferByThread.set(threadId, buf);
    } else {
      if (runId && runId !== 'pending') {
        buf.runId = runId;
      }
      buf.wakeUpCurrentUser = buf.wakeUpCurrentUser || opts.isCurrentUser;
    }

    if (opts.thinkingDelta) {
      buf.thinking += opts.thinkingDelta;
    }
    if (opts.textDelta || opts.newSegment) {
      if (opts.newSegment) {
        if (buf.text.length > 0) {
          if (!buf.text.endsWith('\n\n')) {
            buf.text += '\n\n';
          }
        } else {
          buf.leadingNewSegment = true;
        }
      }
      if (opts.textDelta) {
        buf.text += opts.textDelta;
      }
      buf.hasTextUpdate = true;
    }
    scheduleDeltaFlush();
  };

  return {
    queueStreamingDelta, flushBufferedDeltas,
    dispose() {
      disposed = true;
      cancelScheduledDeltaFlush();
      deltaBufferByThread.clear();
    },
  };
}
