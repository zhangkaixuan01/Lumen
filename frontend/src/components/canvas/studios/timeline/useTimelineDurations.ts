import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import type { LumenMediaNode, LumenNode } from '@/types/canvas';
import { studioSourceKey } from '@/lib/mediaIdentity';
import { probeMediaDurationSec } from './canvasMedia';
import { round3 } from './timelineMath';
import type { TimelineSpec } from './types';
import type { TimelineStateApi } from './useTimelineState';

function probeKey(node: LumenMediaNode) {
  return node.id + '|' + studioSourceKey(node.data.output);
}

export function matchingDurations(nodes: LumenNode[], cache: ReadonlyMap<string, number>) {
  const values: Record<string, number> = Object.create(null);
  if (cache.size) for (const node of nodes) {
    if (node.type !== 'mediaNode' || node.hidden || Number(node.data.output?.duration) > 0) continue;
    const duration = cache.get(probeKey(node));
    if (duration) values[node.id] = duration;
  }
  return values;
}

/** Fill placeholders only in an untouched new cut. Never clamp a saved edit on metadata arrival. */
export function fillNewCut(spec: TimelineSpec, nodes: LumenNode[], measured: Record<string, number>) {
  const sources = new Map<string, LumenMediaNode>();
  for (const node of nodes) if (node.type === 'mediaNode' && !node.hidden) sources.set(node.id, node);
  let changed = false;
  function fill<T extends TimelineSpec['video_clips' | 'voice_clips' | 'sfx_clips'][number]>(
    c: T, placeholder: number,
  ): T {
    if (!c.node_id || c.source_duration_sec != null) return c;
    const source = sources.get(c.node_id);
    if (!source || (source.data.output?.active_version ?? null) !== c.source_version ||
        ('media_type' in c && c.media_type === 'image') ||
        ('source_type' in c && c.source_type !== 'canvas_node')) return c;
    const duration = round3(measured[c.node_id]);
    if (!Number.isFinite(duration) || duration < 0.1) return c;
    const hint = Number(source.data.params?.duration);
    const initial = Number.isFinite(hint) && hint > 0 ? hint : placeholder;
    const expand = c.in_sec < 0.001 && Math.abs(c.out_sec - initial) < 0.05;
    const end = expand ? duration : Math.min(c.out_sec, duration);
    const next = { ...c, source_duration_sec: duration, out_sec: end,
      in_sec: round3(Math.max(0, Math.min(c.in_sec, end - 0.1))) };
    if ('hold_sec' in next && expand && duration > initial) {
      next.hold_sec = round3(Math.max(0, next.hold_sec - (duration - initial)));
    }
    changed = true;
    return next;
  }
  let bgm = spec.bgm;
  if (bgm?.source_type === 'canvas_node' && bgm.node_id && !bgm.source_duration_sec &&
      (sources.get(bgm.node_id)?.data.output?.active_version ?? null) === bgm.source_version && measured[bgm.node_id] >= 0.1) {
    bgm = { ...bgm, source_duration_sec: round3(measured[bgm.node_id]) };
    changed = true;
  }
  const next = { ...spec, bgm,
    video_clips: spec.video_clips.map(c => fill(c, 5)),
    voice_clips: spec.voice_clips.map(c => fill(c, 3)),
    sfx_clips: spec.sfx_clips.map(c => fill(c, 1.5)),
  };
  return changed ? next : spec;
}

export function useTimelineDurations(open: boolean, nodes: LumenNode[], state: TimelineStateApi) {
  const [cache, setCache] = useState(() => new Map<string, number>());
  const measured = useMemo(() => matchingDurations(nodes, cache), [nodes, cache]);
  // A failed URL must not suppress retries with a renewed signature. Only a
  // successful measurement (null here) can be shared across URLs for a file.
  const probes = useRef(new Map<string, string | null>());
  useEffect(() => {
    if (!open) return;
    probes.current = new Map();
    return () => {
      probes.current = new Map();
      setCache(new Map());
    };
  }, [open]);

  const { loaded, nodeId, dirty, spec, backfillDurations } = state;
  useEffect(() => {
    if (!open || !loaded || dirty || nodeId || !Object.keys(measured).length) return;
    backfillDurations(current => current === spec ? fillNewCut(current, nodes, measured) : current);
  }, [open, loaded, dirty, nodeId, spec, nodes, measured, backfillDurations]);

  // Keep probes bound to the exact output and session, including responses
  // that arrive after a collaborator changes the main version.
  const probe = useCallback((candidates: LumenMediaNode[]) => {
    const batch = probes.current;
    const ids = new Set([
      ...spec.video_clips, ...spec.voice_clips, ...spec.sfx_clips, spec.bgm,
    ].map(c => c?.node_id).filter(Boolean));
    let extra = 0;
    for (const node of candidates) {
      const { output, modality } = node.data;
      if (!output?.url || Number(output.duration) > 0 || (modality !== 'video' && modality !== 'audio')) continue;
      if (!ids.has(node.id) && extra++ >= 20) continue;
      const key = probeKey(node);
      const url = output.url;
      const previous = batch.get(key);
      if (previous === null || previous === url) continue;
      batch.set(key, url);
      void probeMediaDurationSec(url, modality).then(duration => {
        if (probes.current !== batch || batch.get(key) !== url || !duration) return;
        batch.set(key, null);
        setCache(prev => new Map(prev).set(key, duration));
      });
    }
  }, [spec]);
  return { measured, probe };
}
