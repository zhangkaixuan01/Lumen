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
    if (!input) continue;
    input.ids.add(source);
    input.links.push({ source, slot: data?.slot, relation: data?.relation });
  }
  return inputs;
}

// Observe the whole run, including edits that finish between waves. A failed
// input blocks only the consumers that depend on it.
export function watchGroupWrites(inputs: Map<string, Input>) {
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
        await waitForNodeWrites([source]);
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

export function groupNodeBusy(info: NodeRuntimeInfo | undefined) {
  return info?.lockedByAgent || info?.status === 'queued' ||
    info?.status === 'planning' || info?.status === 'generating';
}
