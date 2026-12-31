import { searchStatus } from './nodeStatus';
import { parseSrtText } from '@/components/canvas/studios/timeline/subtitleImport';
import type {
  CanvasCommentItem,
  LumenNode,
  NodeStatus,
  ReceptionMessage,
  TaskBoardItem,
} from '@/types/canvas';

type Source = 'title' | 'prompt' | 'text' | 'transcript' | 'subtitle' | 'comment';
export interface SearchHit {
  source: Source;
  snippet: string;
  seconds?: number;
}

// Search only the visible, current graph, never historical versions or provider payloads.
export function findNodeText(
  nodes: LumenNode[],
  comments: CanvasCommentItem[],
  query: string,
  titlesOnly = false,
) {
  const key = query.trim().toLowerCase();
  const result = new Map<string, SearchHit>();
  if (!key) return result;
  const visible = new Set<string>();
  const match = (id: string, source: Source, value: unknown, time?: unknown) => {
    if (typeof value !== 'string' || result.has(id)) return;
    const index = value.toLowerCase().indexOf(key);
    if (index < 0) return;
    result.set(id, {
      source,
      snippet: (index > 20 ? '…' : '') + value.slice(Math.max(0, index - 20), index + key.length + 45),
      seconds: typeof time === 'number' && Number.isFinite(time) && time >= 0 ? time : undefined,
    });
  };
  for (const node of nodes) {
    if (node.hidden) continue;
    const id = node.id;
    visible.add(id);
    match(id, 'title', node.data.title);
    if (titlesOnly || result.has(id) || node.type !== 'mediaNode') continue;
    const { output, prompt, timelineSpec, params } = node.data;
    match(id, 'prompt', prompt);
    match(id, 'text', output?.text);
    match(id, 'transcript', output?.transcript);
    if (result.has(id)) continue;
    const spec = timelineSpec ?? params?.timeline_spec;
    const subtitle = (spec as { subtitle?: { cues?: unknown[] } } | undefined)?.subtitle;
    if (Array.isArray(subtitle?.cues)) {
      for (const cue of subtitle.cues) {
        if (!cue || typeof cue !== 'object' || !('text' in cue)) continue;
        match(id, 'subtitle', cue.text, 'start_sec' in cue ? cue.start_sec : undefined);
        if (result.has(id)) break;
      }
    } else if (
      !spec &&
      typeof output?.subtitle_srt === 'string' &&
      output.subtitle_srt.toLowerCase().includes(key)
    ) {
      try {
        for (const cue of parseSrtText(output.subtitle_srt)) match(id, 'subtitle', cue.text, cue.start_sec);
      } catch {
        /* Incomplete legacy captions have no reliable timing. */
        match(id, 'subtitle', output.subtitle_srt);
      }
    }
  }
  if (!titlesOnly)
    for (const comment of comments) {
      const id = comment?.node_id;
      if (!id || !visible.has(id)) continue;
      match(id, 'comment', comment.text);
      if (Array.isArray(comment.replies))
        for (const reply of comment.replies) match(id, 'comment', reply?.text);
    }
  return result;
}

// A step can read or merely mention a card. Only committed changes and completed
// tasks in the current turn may appear here. Never fall through to a previous run.
export function turnChanges(messages: ReceptionMessage[] = [], active?: string, tasks: TaskBoardItem[] = []) {
  const ids = new Set<string>();
  const last = messages[messages.length - 1];
  const run = active || last?.runId;
  if (!run) return ids;
  for (let i = messages.length - 1; i >= 0; i--) {
    const message = messages[i];
    if (message.role === 'user' || message.runId !== run) break;
    if (message.reverted) return new Set<string>();
    for (const id of message.changesetSummary?.changed_node_ids ?? []) ids.add(id);
  }
  for (const task of tasks) {
    if (task.runId === run && task.status === 'completed' && task.targetNodeId) ids.add(task.targetNodeId);
  }
  return ids;
}

export type SearchFilter = 'all' | 'review' | 'failed' | 'busy' | 'turn';

export function searchResults(
  nodes: LumenNode[],
  type: string,
  filter: SearchFilter,
  hits: Map<string, SearchHit> | undefined,
  statuses: Record<string, { status: NodeStatus }>,
  awaiting: Record<string, true>,
  turn: Set<string>,
  recent?: (id: string) => number | undefined,
) {
  const results = [];
  for (const node of nodes) {
    if (node.hidden || (hits && !hits.has(node.id))) continue;
    const modality = node.type === 'groupNode' ? 'group' : node.data.modality;
    if (type !== 'all' && modality !== type) continue;
    const state = searchStatus(statuses[node.id]?.status, !!awaiting[node.id]);
    if (filter === 'turn' ? !turn.has(node.id) : filter !== 'all' && filter !== state) continue;
    results.push({ node, state, updatedAt: recent?.(node.id) });
  }
  if (recent) results.sort((a, b) => (b.updatedAt ?? 0) - (a.updatedAt ?? 0));
  return results;
}
