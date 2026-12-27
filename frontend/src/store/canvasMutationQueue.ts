import { getCanvasSessionGeneration, nodePatchQueue } from './canvasSession';

// Background edits handle their own failures. A dependent operation must still
// see a failure in the chain, including an edge write shared by two queues.
type Failure = { error: unknown };
const failures = new WeakMap<Promise<void>, Failure>();

// A new write can start and finish on one input while another input is
// still saving. Sampling the tails alone would miss that failure.
type Observer = (id: string, failure: Failure) => void;
const observers = new Map<string, Set<Observer>>();

export function observeWriteFailures(ids: Set<string>, observer: Observer) {
  for (const id of ids) {
    let listeners = observers.get(id);
    if (!listeners) observers.set(id, listeners = new Set());
    listeners.add(observer);
  }
  return () => {
    for (const id of ids) {
      const listeners = observers.get(id);
      listeners?.delete(observer);
      if (!listeners?.size) observers.delete(id);
    }
  };
}

// Track the whole read interval. A save can start and finish between two
// samples of nodePatchQueue, leaving a response stale even with no tail.
const activeReads = new Set<Set<string>>();

export function trackNodeWrites() {
  const ids = new Set(nodePatchQueue.keys());
  activeReads.add(ids);
  return { ids, stop: () => activeReads.delete(ids) };
}

function pending(ids: string[]) {
  return [...new Set(ids.map((id) => nodePatchQueue.get(id)).filter(
    (item): item is Promise<void> => item !== undefined,
  ))];
}

export function queueNodeWrites(
  ids: string[],
  write: () => Promise<void>,
  onError: (error: unknown) => void,
  rethrow = false,
): Promise<void> {
  const generation = getCanvasSessionGeneration();
  const previous = pending(ids);
  const tracked = Promise.all(previous).then(async () => {
    for (const p of previous) {
      const failure = failures.get(p);
      if (failure) {
        failures.set(tracked, failure);
        if (rethrow) return;
        break;
      }
    }
    await write();
  }).catch((error: unknown) => {
    failures.set(tracked, { error });
    onError(error);
  }).finally(() => {
    // A second user may already be saving the same shared node. Report the
    // original failure to its caller and keep observers scoped to that session.
    const failure = generation === getCanvasSessionGeneration() ? failures.get(tracked) : undefined;
    for (const id of ids) {
      if (failure) observers.get(id)?.forEach((notify) => notify(id, failure));
      if (nodePatchQueue.get(id) === tracked) nodePatchQueue.delete(id);
    }
  });
  for (const id of ids) {
    nodePatchQueue.set(id, tracked);
    for (const read of activeReads) read.add(id);
  }
  return rethrow ? requireSuccess(tracked) : tracked;
}

async function requireSuccess(write: Promise<void>) {
  await write;
  const failure = failures.get(write);
  if (failure) throw failure.error;
}

// A deadline stops the dependent action, never retries or cancels an ambiguous
// write. Stay subscribed to later edits queued while the original ones settle.
export async function waitForNodeWrites(
  ids: string[],
  ownWrite?: Promise<void>,
  timeoutMs = 30_000,
  signal?: AbortSignal,
): Promise<void> {
  let writes = pending(ids).map(requireSuccess);
  if (ownWrite) writes.push(ownWrite);
  if (!writes.length) return;
  let timer: ReturnType<typeof setTimeout> | undefined;
  let observed: Failure | undefined;
  const stop = observeWriteFailures(new Set(ids), (_, failure) => { observed ??= failure; });
  let abort!: () => void;
  const deadline = new Promise<never>((_, reject) => {
    abort = () => reject(new Error('已停止等待保存'));
    if (signal?.aborted) abort();
    else signal?.addEventListener('abort', abort, { once: true });
    timer = setTimeout(() => reject(new Error('等待画布保存超时，请核对节点状态后重试')), timeoutMs);
  });
  try {
    while (writes.length) {
      await Promise.race([Promise.all(writes), deadline]);
      if (observed) throw observed.error;
      writes = pending(ids).map(requireSuccess);
    }
  } finally {
    signal?.removeEventListener('abort', abort);
    stop();
    clearTimeout(timer);
  }
}
