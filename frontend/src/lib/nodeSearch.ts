import { parseSrtText } from '@/components/canvas/studios/timeline/subtitleImport';
import type { CanvasCommentItem, LumenNode } from '@/types/canvas';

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
        for (const cue of parseSrtText(output.subtitle_srt))
          match(id, 'subtitle', cue.text, cue.start_sec);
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
