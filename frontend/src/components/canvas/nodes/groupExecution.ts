import { readDirectJobs } from '@/api/canvasElements';
import { observeWriteFailures, waitForNodeWrites } from '@/store/canvasMutationQueue';
import { isJsonValueEqual } from '@/store/canvasHistory';
import type { NodeRuntimeInfo } from '@/store/runtimeState';
import type { LumenEdge } from '@/types/canvas';

type Link = Pick<LumenEdge, 'source' | 'target' | 'data'>;
type Input = {
  ids: Set<string>;
  links: { source: string; slot?: string; relation?: string }[];
};

export function groupInputs(ids: Set<string>, edges: Link[]) {
  const inputs = new Map<string, Input>();
  for (const id of ids) inputs.set(id, { ids: new Set([id]), links: [] });
  for (const { target, source, data } of edges) {
    const input = inputs.get(target);
    if (!input || String(data?.relation ?? '').trim().toLowerCase() === 'derived') continue;
    input.ids.add(source);
    input.links.push({ source, slot: data?.slot, relation: data?.relation });
  }
  return inputs;
}

// Observe the whole run, including edits that finish between waves. A failed
// input blocks only the consumers that depend on it.
export function watchGroupWrites(inputs: Map<string, Input>, signal?: AbortSignal) {
  const failed = new Set<string>();
  const ids = new Set<string>();
  for (const input of inputs.values()) input.ids.forEach((id) => ids.add(id));
  const stop = observeWriteFailures(ids, (id) => failed.add(id));
  async function wait(wave?: Set<string>) {
    const dependencies = new Set<string>();
    for (const id of wave ?? inputs.keys()) {
      inputs.get(id)?.ids.forEach((source) => dependencies.add(source));
    }
    await Promise.all([...dependencies].map(async (source) => {
      try {
        await waitForNodeWrites([source], undefined, 30_000, signal);
      } catch {
        failed.add(source);
      }
    }));
  }
  function ready(id: string, live: Input, existing: Set<string>, pending: (id: string) => boolean) {
    const original = inputs.get(id);
    return original && isJsonValueEqual(original.links, live.links) &&
      [...original.ids].every((source) => existing.has(source) && !failed.has(source) && !pending(source));
  }
  return { wait, ready, stop };
}

// A missing parent can also indicate a cycle in an older canvas. Never
// serialize an undefined receipt, which would silently drop that dependency.
export function groupParentRequests(parents: string[], successful: ReadonlyMap<string, string>) {
  const entries: [string, string][] = [];
  for (const parent of parents) {
    const request = successful.get(parent);
    if (!request) return;
    entries.push([parent, request]);
  }
  return Object.fromEntries(entries);
}

export function groupNodeBusy(info: NodeRuntimeInfo | undefined) {
  return info?.lockedByAgent || info?.status === 'queued' ||
    info?.status === 'planning' || info?.status === 'generating';
}

function pause(signal: AbortSignal, ms: number) {
  if (signal.aborted) return Promise.resolve();
  return new Promise<void>((resolve) => {
    const timer = setTimeout(finish, ms);
    function finish() {
      clearTimeout(timer);
      signal.removeEventListener('abort', finish);
      resolve();
    }
    signal.addEventListener('abort', finish, { once: true });
  });
}

// Only a receipt for this submission can unblock a dependent wave. A previous
// version on the node, or a later unrelated SSE event, is not a receipt.
export async function waitForWaveSettlement(
  canvasId: string, requests: Map<string, string>, signal: AbortSignal,
  timeoutMs = 60 * 60_000,
) {
  const pending = new Map(requests);
  const outcomes = new Map<string, string>();
  const start = Date.now();
  let delay = 1000;
  const lastRead = new Map<string, number>();
  while (pending.size && !signal.aborted && Date.now() - start < timeoutMs) {
    const entries = [...pending];
    for (let i = 0; i < entries.length && !signal.aborted; i += 50) {
      const batch = entries.slice(i, i + 50);
      const controller = new AbortController();
      const abort = () => controller.abort();
      signal.addEventListener('abort', abort, { once: true });
      const timer = setTimeout(abort, 10_000);
      try {
        const rows = await readDirectJobs(canvasId, batch.map(([, key]) => key), controller.signal);
        for (const [id, key] of batch) {
          lastRead.set(id, Date.now());
          const row = rows[key];
          if (!row || row.node_id !== id) {
            if (Date.now() - start < 30_000) continue;
            outcomes.set(id, 'unconfirmed');
          } else {
            if (row.status === 'queued' || row.status === 'running') continue;
            outcomes.set(id, row.status);
          }
          pending.delete(id);
        }
      } catch {
        // A failing batch must not starve independent branches.
        for (const [id] of batch) {
          if (Date.now() - (lastRead.get(id) ?? start) >= 60_000) {
            pending.delete(id);
            outcomes.set(id, 'unconfirmed');
          }
        }
      } finally {
        clearTimeout(timer);
        signal.removeEventListener('abort', abort);
      }
    }
    if (!pending.size) break;
    await pause(signal, delay);
    delay = Math.min(5000, delay * 2);
  }
  for (const id of pending.keys()) outcomes.set(id, 'unconfirmed');
  return outcomes;
}
