import type { LumenEdge, LumenNode, MediaNodeData } from '@/types/canvas';

type Graph = { nodes: LumenNode[]; edges: LumenEdge[] };
// Zundo stores the pre-edit snapshot. Keep the matching post-edit references to distinguish
// fields this operation touched from changes arriving via SSE while tracking was paused.
const results = new WeakMap<object, Graph & { layoutIds?: string[] }>();

// A selection is optimistic. The server may omit null fields and increments
// the timeline revision when it restores a version's private snapshot.
const selections = new WeakMap<object, { output: object; revision: number }>();

export function confirmVersionSelection(optimistic: object, output: object, revision: number) {
  selections.set(optimistic, { output, revision });
}

export function versionBaseline(previous: MediaNodeData) {
  const selection = previous.output && selections.get(previous.output);
  return {
    active_version: previous.output?.active_version ?? null,
    active_version_id: previous.output?.active_version_id ?? null,
    timeline_revision: selection?.revision ?? previous.timelineSpec?.revision ?? 0,
  };
}

function emptyOutput(value: unknown) {
  return value == null || (typeof value === 'object' && Object.keys(value).length === 0);
}

// A switch receipt includes all retained versions. The following bootstrap may
// return those same entries with counters, or only its active entry. Compare
// against that exact projection, never against the version number alone.
function matchesVersionProjection(confirmed: object, live: object) {
  type Output = NonNullable<MediaNodeData['output']>;
  const receipt = confirmed as Output;
  const current = live as Output;
  const versions = receipt.versions;
  if (!versions?.length || receipt.versions_trimmed ||
      current.versions_count !== versions.length ||
      current.versions_max_version !== Math.max(...versions.map(v => v.version))) return false;
  const { versions_count, versions_max_version, versions_trimmed, ...display } = current;
  if (!versions_trimmed) return isJsonValueEqual(receipt, display);
  const active = versions.find(v => v.version === receipt.active_version &&
    (!receipt.active_version_id || v.id === receipt.active_version_id));
  return Boolean(active && isJsonValueEqual({ ...receipt, versions: [active] }, display));
}

function matchesWrittenOutput(written: unknown, live: unknown) {
  if (emptyOutput(written) && emptyOutput(live)) return true;
  if (!written || typeof written !== 'object' || !live || typeof live !== 'object') return false;
  const receipt = selections.get(written);
  const confirmed = receipt?.output ?? written;
  if (isJsonValueEqual(confirmed, live) || (receipt && matchesVersionProjection(confirmed, live))) return true;
  // Bootstrap adds display counters even to a single complete upload.
  // A hidden version or any other content change must still prevent undo.
  const single = (value: object) => {
    const { versions_count = 1, versions_max_version = 1, ...output } = value as NonNullable<MediaNodeData['output']>;
    if (output.source !== 'upload' || output.active_version !== 1 || output.versions?.length !== 1 ||
        versions_count !== 1 || versions_max_version !== 1) return value;
    const file = output.versions[0];
    if (file.source !== 'upload' || file.version !== 1 || output.versions_trimmed) return value;
    // An SSE projection can arrive before the upload PATCH resolves. Mirror only
    // the first-import normalization accepted by _validate_initial_upload_undo.
    if (output.active_version_id == null) delete output.active_version_id;
    if (output.versions_trimmed === false) delete output.versions_trimmed;
    if (!Object.hasOwn(output, 'prompt') && file.prompt !== undefined) output.prompt = file.prompt;
    if (output.is_draft === false && !Object.hasOwn(file, 'is_draft')) delete output.is_draft;
    return output;
  };
  return isJsonValueEqual(single(confirmed), single(live));
}

export function historyOutputBaseline(previous: MediaNodeData, next: MediaNodeData) {
  const output = previous.output;
  // A normal PATCH merges output. Undoing the first upload is the one case
  // where we intend to remove the entire result, including its only version.
  const clear = emptyOutput(next.output) &&
    output?.source === 'upload' && output.active_version === 1 &&
    output.versions?.length === 1 && (output.versions_count ?? 1) === 1;
  return { ...versionBaseline(previous), ...(clear ? { initial_upload: output } : {}) };
}

export function rememberGraphEdit(before: Graph, after: Graph): Graph {
  const snapshot = { nodes: before.nodes, edges: before.edges };
  results.set(snapshot, { nodes: after.nodes, edges: after.edges });
  return snapshot;
}

export function isJsonValueEqual(a: unknown, b: unknown): boolean {
  if (Object.is(a, b)) return true;
  if (a === null || b === null || typeof a !== 'object' || typeof b !== 'object') {
    return false;
  }
  if (Array.isArray(a)) {
    if (!Array.isArray(b) || a.length !== b.length) return false;
    for (let i = 0; i < a.length; i += 1) {
      if (!isJsonValueEqual(a[i], b[i])) return false;
    }
    return true;
  }
  if (Array.isArray(b)) return false;
  const objA = a as Record<string, unknown>;
  const objB = b as Record<string, unknown>;
  const keysA = Object.keys(objA).filter((key) => objA[key] !== undefined);
  const keysB = Object.keys(objB).filter((key) => objB[key] !== undefined);
  if (keysA.length !== keysB.length) return false;
  for (let i = 0; i < keysA.length; i += 1) {
    const key = keysA[i];
    if (!Object.prototype.hasOwnProperty.call(objB, key)) return false;
    if (!isJsonValueEqual(objA[key], objB[key])) return false;
  }
  return true;
}

function inverseFields(previous: object, written: object, current: object) {
  const old = previous as Record<string, unknown>;
  const next = written as Record<string, unknown>;
  const live = current as Record<string, unknown>;
  // Uploads and switches change the media and its source/model together.
  // If a collaborator has replaced the result, undoing just the config would
  // silently remove the new file's upload markers or restore the wrong model.
  if (old.output !== next.output &&
      [previous, written].some(data => (data as MediaNodeData).params?.source === 'upload' ||
        (data as MediaNodeData).output?.source === 'upload') &&
      !isJsonValueEqual(old.output, next.output) &&
      !isJsonValueEqual(next.output, live.output) &&
      !matchesWrittenOutput(next.output, live.output)) {
    return current;
  }
  const merged = { ...live };
  for (const key of new Set([...Object.keys(old), ...Object.keys(next)])) {
    if (key === 'timelineSpec' || key === 'created_at') continue;
    if (key === 'data' && old[key] && next[key] && live[key]) {
      if (old[key] !== next[key]) {
        merged[key] = inverseFields(old[key] as object, next[key] as object, live[key] as object);
      }
    } else if (
      !isJsonValueEqual(old[key], next[key]) &&
      (isJsonValueEqual(next[key], live[key]) ||
        (key === 'output' && matchesWrittenOutput(next[key], live[key])))
    ) {
      if (key in old) merged[key] = old[key];
      else delete merged[key];
    }
  }
  return merged;
}

function inverseItems<T extends { id: string }>(previous: T[], written: T[], current: T[]): T[] {
  if (previous === written) return current;
  const was = new Map(previous.map((item) => [item.id, item]));
  const after = new Map(written.map((item) => [item.id, item]));
  const active = new Set(current.map((item) => item.id));
  const items: T[] = [];
  for (const item of current) {
    const old = was.get(item.id);
    const next = after.get(item.id);
    if (!old && next) continue;
    if (!old || !next || old === next) items.push(item);
    else items.push(inverseFields(old, next, item) as T);
  }
  previous.forEach((item, index) => {
    if (!after.has(item.id) && !active.has(item.id)) items.splice(index, 0, item);
  });
  return items;
}

// Branch creation connects its edges synchronously while history tracking is paused.
export function completeGraphEdit(entry: Partial<Graph> | undefined, before: Graph, after: Graph) {
  if (!entry) return;
  const written = results.get(entry);
  if (written?.nodes === before.nodes && written.edges === before.edges) {
    results.set(entry, { nodes: after.nodes, edges: after.edges });
  }
}

// The first drag frame is recorded. Capture the actual drop position, including group members,
// so a later position change by a collaborator cannot be mistaken for our drag.
export function finishGraphDrag(entry: Partial<Graph> | undefined, dropped: LumenNode[]) {
  if (!entry?.nodes) return;
  const written = results.get(entry);
  if (!written?.nodes.some((node) => node.dragging)) return;
  const final = new Map(dropped.map((node) => [node.id, node]));
  const original = new Map(entry.nodes.map((node) => [node.id, node]));
  written.nodes = written.nodes.map((node) => {
    const last = final.get(node.id);
    const first = original.get(node.id);
    if (!last || !first || (!node.dragging && first.position === node.position)) return node;
    return { ...node, position: last.position, dragging: last.dragging };
  });
}

function creationContent(node: LumenNode) {
  if (node.type === 'groupNode') return node.data;
  const { created_at, output, ...data } = node.data;
  // Loading hidden versions and receiving server timestamps are not edits.
  const { versions, versions_count, versions_trimmed, versions_max_version, ...active } =
    output ?? {};
  return {
    ...data,
    output: active,
    count: versions_count ?? versions?.length ?? 0,
  };
}

// Preserve the read set on both sides of an arrangement. Normal drags and
// unrelated edits retain their own field-by-field undo rules.
export function rememberLayout(entry: Partial<Graph> | undefined, ids: string[]) {
  const result = entry && results.get(entry);
  if (result) result.layoutIds = ids;
}

export function layoutDependencies(entry: Partial<Graph>) {
  return results.get(entry)?.layoutIds;
}

function sameLayout(ids: string[], written: LumenNode[], current: LumenNode[]) {
  const expected = new Map(written.map((n) => [n.id, n]));
  const live = new Map(current.map((n) => [n.id, n]));
  return ids.every((id) => {
    const a = expected.get(id),
      b = live.get(id);
    if (
      !a ||
      !b ||
      a.type !== b.type ||
      !!a.data.locked !== !!b.data.locked ||
      !isJsonValueEqual(a.position, b.position)
    )
      return false;
    if (a.type === 'groupNode' && b.type === 'groupNode') {
      return (
        a.style?.width === b.style?.width &&
        a.style?.height === b.style?.height &&
        isJsonValueEqual(a.data.memberNodeIds, b.data.memberNodeIds)
      );
    }
    return (
      a.type === 'mediaNode' &&
      b.type === 'mediaNode' &&
      a.data.cardWidth === b.data.cardWidth &&
      a.data.cardHeight === b.data.cardHeight
    );
  });
}

export function prepareHistoryStep(entry: Partial<Graph> | undefined, live: Graph): boolean {
  if (!entry?.nodes || !entry.edges) return false;
  const written = results.get(entry);
  if (!written) return false;
  if (written.layoutIds && !sameLayout(written.layoutIds, written.nodes, live.nodes)) return false;
  if (entry.nodes !== written.nodes) {
    const existing = new Set(entry.nodes.map((node) => node.id));
    const created = new Map(
      written.nodes.filter((node) => !existing.has(node.id)).map((node) => [node.id, node]),
    );
    if (created.size) {
      for (const node of live.nodes) {
        const added = created.get(node.id);
        if (!added || added === node) continue;
        if (
          !isJsonValueEqual(added.position, node.position) ||
          !isJsonValueEqual(creationContent(added), creationContent(node))
        )
          return false;
      }
      const connected = new Set(written.edges.map((edge) => edge.id));
      if (
        live.edges.some(
          (edge) =>
            (created.has(edge.source) || created.has(edge.target)) && !connected.has(edge.id),
        )
      )
        return false;
    }
  }
  entry.nodes = inverseItems(entry.nodes, written.nodes, live.nodes);
  entry.edges = inverseItems(entry.edges, written.edges, live.edges);
  return true;
}

export function changedConfig(before: string, after: string) {
  const old = JSON.parse(before);
  const next = JSON.parse(after);
  const config: Record<string, unknown> = {};
  const expected: Record<string, unknown> = {};
  for (const key of new Set([...Object.keys(old), ...Object.keys(next)])) {
    if (key === 'timeline_spec' || isJsonValueEqual(old[key], next[key])) continue;
    config[key] = next[key] ?? null;
    expected[key] = old[key] ?? null;
  }
  return { config, expected };
}

export function mediaEdit(
  data: MediaNodeData,
  previous: MediaNodeData,
  patch: Partial<MediaNodeData>,
) {
  const config: Record<string, unknown> = {};
  const expected: Record<string, unknown> = {};
  const fields = {
    prompt: 'prompt',
    model: 'model',
    params: 'params',
    pinColor: 'pin_color',
    pinColors: 'pin_colors',
    cardColor: 'card_color',
    locked: 'locked',
    agentName: 'agent_name',
    agentColor: 'agent_color',
    agentRole: 'agent_role',
  };
  for (const key of Object.keys(fields) as (keyof typeof fields)[]) {
    if (
      key in patch ||
      ((key === 'pinColor' || key === 'pinColors') && ('pinColor' in patch || 'pinColors' in patch))
    )
      config[fields[key]] = data[key] ?? null;
  }
  if ('title' in patch) expected.title = previous.title;
  if ('executionMode' in patch) expected.execution_mode = previous.executionMode;
  const priorConfig = {
    ...('model' in patch ? { model: previous.model ?? null } : {}),
    ...('agentName' in patch ? { agent_name: previous.agentName ?? null } : {}),
    ...('agentColor' in patch ? { agent_color: previous.agentColor ?? null } : {}),
    ...('agentRole' in patch ? { agent_role: previous.agentRole ?? null } : {}),
    ...('pinColor' in patch || 'pinColors' in patch
      ? { pin_colors: previous.pinColors ?? (previous.pinColor ? [previous.pinColor] : []) }
      : {}),
    ...('prompt' in patch ? { prompt: previous.prompt ?? '' } : {}),
    ...('params' in patch ? { params: previous.params ?? {} } : {}),
    ...('locked' in patch ? { locked: !!previous.locked } : {}),
    ...('cardColor' in patch ? { card_color: previous.cardColor ?? 'default' } : {}),
  };
  if (Object.keys(priorConfig).length) expected.config = priorConfig;
  return {
    ...('title' in patch ? { title: data.title } : {}),
    ...('executionMode' in patch ? { execution_mode: data.executionMode } : {}),
    ...(Object.keys(config).length ? { config } : {}),
    ...(Object.keys(expected).length ? { expected } : {}),
    ...(patch.output ? { output: data.output as Record<string, unknown> } : {}),
  };
}

interface HistoryEdgeChange {
  id: string;
  source: string;
  target: string;
  sourceHandle: string | null;
  targetHandle: string | null;
  prevEd?: LumenEdge;
  slot: string | null;
  curMeta: Record<string, unknown>;
}

type HistoryNodePatch = {
  id: string;
  payload: { config?: Record<string, unknown>; expected?: Record<string, unknown> };
};

// Undo/redo must use the same atomic slot exchange as the original edit.
// Only fold a sibling into slot_changes if nothing else about it changed.
export function groupFrameEdits<T extends HistoryEdgeChange, P extends HistoryNodePatch>(
  edges: T[], nodes: P[],
) {
  const byTarget = new Map<string, T[]>();
  const isFrame = (slot?: string | null) => slot === 'first_frame' || slot === 'last_frame';
  for (const item of edges) {
    if (!isFrame(item.slot) && !isFrame(item.prevEd?.data?.slot)) continue;
    const group = byTarget.get(item.target) ?? [];
    group.push(item);
    byTarget.set(item.target, group);
  }
  function slotOnly(item: T) {
    const prev = item.prevEd;
    return prev && item.slot && prev.data?.slot !== item.slot &&
      prev.source === item.source && prev.target === item.target &&
      (prev.sourceHandle ?? null) === item.sourceHandle && (prev.targetHandle ?? null) === item.targetHandle &&
      isJsonValueEqual({ ...prev.data, created_at: undefined, slot: item.slot }, item.curMeta);
  }
  const linked = new Map<string, {
    slot_changes: { id: string; slot: string; expected_slot: string | null; expected: Record<string, unknown> }[];
    node_changes?: { id: string; config: Record<string, unknown>; expected: Record<string, unknown> }[];
  }>();
  const siblings = new Set<string>();
  const merged = new Set<string>();
  const patches = new Map(nodes.map(n => [n.id, n.payload]));
  for (const [target, pair] of byTarget) {
    if (pair.length !== 2) continue;
    const [primary, sibling] = slotOnly(pair[1]) ? pair : [pair[1], pair[0]];
    if (!slotOnly(sibling) || !sibling.slot) continue;
    const payload = patches.get(target);
    const config = payload?.config;
    const expected = payload?.expected?.config;
    const includeConfig = config && expected && typeof expected === 'object' &&
      Object.keys(payload).every(k => k === 'config' || k === 'expected') &&
      Object.keys(config).every(k => k === 'params' || k === 'model');
    if (includeConfig) merged.add(target);
    siblings.add(sibling.id);
    linked.set(primary.id, {
      slot_changes: [{
        id: sibling.id, slot: sibling.slot, expected_slot: sibling.prevEd?.data?.slot ?? null,
        expected: {
          source_node_id: sibling.source, target_node_id: sibling.target,
          source_handle: sibling.sourceHandle, target_handle: sibling.targetHandle,
        },
      }],
      ...(includeConfig ? { node_changes: [{ id: target, config, expected: expected as Record<string, unknown> }] } : {}),
    });
  }
  return {
    edges: edges.filter(e => !siblings.has(e.id)),
    nodes: nodes.filter(n => !merged.has(n.id)),
    linked,
  };
}
