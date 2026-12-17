/**
 * Canvas-node helpers shared by the Timeline Studio (moved out of the legacy StoryboardPlayerModal).
 */
import { hasRealVideoPosterUrl, isPlayableCanvasVideoNode } from '@/lib/mediaTools';
import type { LumenEdge, LumenMediaNode, LumenNode } from '@/types/canvas';
import type { TimelineMediaInfo } from './types';

export { isPlayableCanvasVideoNode };

export function isPlayableCanvasImageNode(node: LumenNode): node is LumenMediaNode {
  return (
    node.type === 'mediaNode' &&
    !node.hidden &&
    node.data.modality === 'image' &&
    Boolean(node.data.output?.url)
  );
}

export function isPlayableCanvasAudioNode(node: LumenNode): node is LumenMediaNode {
  return (
    node.type === 'mediaNode' &&
    !node.hidden &&
    node.data.modality === 'audio' &&
    Boolean(node.data.output?.url)
  );
}

export function isCanvasTextNodeWithContent(node: LumenNode): node is LumenMediaNode {
  return (
    node.type === 'mediaNode' &&
    !node.hidden &&
    node.data.modality === 'text' &&
    Boolean((node.data.output?.text || node.data.prompt || '').trim())
  );
}

export function getTextNodeBody(node: LumenMediaNode): string {
  return (node.data.output?.text || node.data.prompt || '').trim();
}

export function isSubtitleLikeTextNode(node: LumenMediaNode): boolean {
  const title = (node.data.title || '').trim();
  const body = getTextNodeBody(node);
  return title.includes('字幕') || body.includes('-->') || body.includes('字幕');
}

export type AudioRole = 'music' | 'sfx' | 'voice';

/** Classify an audio node by `params.purpose` (+ light heuristics on track metadata/title). */
export function resolveAudioRole(node: LumenMediaNode): AudioRole {
  const params = node.data.params ?? {};
  const purpose = String(params.purpose ?? params.audio_task_type ?? '')
    .trim()
    .toLowerCase();
  if (purpose === 'music' || purpose === 'bgm') return 'music';
  if (purpose === 'sfx' || purpose === 'sound_effect') return 'sfx';
  if (purpose === 'voice' || purpose === 'tts' || purpose === 'dubbing') return 'voice';
  const trackType = String(node.data.output?.track_type ?? '').toLowerCase();
  if (trackType.includes('music') || trackType.includes('bgm')) return 'music';
  if (trackType.includes('sfx')) return 'sfx';
  const title = node.data.title || '';
  if (/配乐|BGM|背景音乐|音乐/i.test(title)) return 'music';
  if (/音效|SFX/i.test(title)) return 'sfx';
  return 'voice';
}

export function resolveAbsoluteAssetUrl(rawUrl?: string | null): string {
  if (!rawUrl || !rawUrl.trim()) return '';
  if (rawUrl.startsWith('data:') || rawUrl.startsWith('blob:')) return rawUrl;
  try {
    return new URL(rawUrl, window.location.href).href;
  } catch {
    return rawUrl;
  }
}

export function isSameOriginUrl(rawUrl: string): boolean {
  if (!rawUrl) return false;
  if (rawUrl.startsWith('/') && !rawUrl.startsWith('//')) return true;
  if (rawUrl.startsWith('blob:') || rawUrl.startsWith('data:')) return true;
  try {
    return new URL(rawUrl, window.location.href).origin === window.location.origin;
  } catch {
    return false;
  }
}

export function resolveNodePosterUrl(node: LumenMediaNode): string {
  const out = node.data.output;
  if (node.data.modality === 'image') {
    return (out?.thumbnail_url || out?.url || '').trim();
  }
  const videoUrl = out?.url || '';
  const thumb = out?.thumbnail_url || '';
  if (hasRealVideoPosterUrl(thumb, videoUrl)) return thumb;
  const first = out?.first_frame_url || '';
  if (hasRealVideoPosterUrl(first, videoUrl)) return first;
  return '';
}

export function estimateNodeDurationSec(
  node: LumenMediaNode,
  measured?: Record<string, number>,
): number | null {
  if (node.data.modality === 'image') return 3.0;
  const m = measured?.[node.id];
  if (typeof m === 'number' && Number.isFinite(m) && m > 0) return m;
  const outDur = Number(node.data.output?.duration);
  if (Number.isFinite(outDur) && outDur > 0) return outDur;
  const paramDur = Number(node.data.params?.duration);
  if (Number.isFinite(paramDur) && paramDur > 0) return paramDur;
  return null;
}

function ratioFromDimensions(width: unknown, height: unknown): string | null {
  const w = Number(width);
  const h = Number(height);
  if (!Number.isFinite(w) || !Number.isFinite(h) || w <= 0 || h <= 0) return null;
  const r = w / h;
  const presets: [string, number][] = [
    ['16:9', 16 / 9],
    ['9:16', 9 / 16],
    ['1:1', 1],
    ['4:3', 4 / 3],
    ['3:4', 3 / 4],
    ['21:9', 21 / 9],
  ];
  let best = presets[0][0];
  let bestDiff = Infinity;
  for (const [label, val] of presets) {
    const diff = Math.abs(r - val) / val;
    if (diff < bestDiff) {
      bestDiff = diff;
      best = label;
    }
  }
  return bestDiff <= 0.12 ? best : `${Math.round(w)}:${Math.round(h)}`;
}

export function resolveShotAspectRatio(node: LumenMediaNode): string {
  const out = node.data.output as (Record<string, unknown> & typeof node.data.output) | undefined;
  const outRatio = out?.ratio;
  if (typeof outRatio === 'string' && outRatio.trim() && outRatio !== 'auto' && outRatio !== 'adaptive') {
    return outRatio.trim();
  }
  const dimRatio = ratioFromDimensions(out?.width, out?.height);
  if (dimRatio) return dimRatio;
  const paramRatio = node.data.params?.ratio;
  if (typeof paramRatio === 'string' && paramRatio.trim() && paramRatio !== 'adaptive' && paramRatio !== 'auto') {
    return paramRatio.trim();
  }
  return '16:9';
}

export function buildMediaInfo(
  node: LumenMediaNode,
  measured?: Record<string, number>,
): TimelineMediaInfo {
  const modality = node.data.modality;
  const playableUrl =
    modality === 'video'
      ? isPlayableCanvasVideoNode(node)
        ? node.data.output?.url || ''
        : ''
      : modality === 'audio'
        ? isPlayableCanvasAudioNode(node)
          ? node.data.output?.url || ''
          : ''
        : modality === 'image'
          ? isPlayableCanvasImageNode(node)
            ? node.data.output?.url || ''
            : ''
          : node.data.output?.url || '';
  return {
    nodeId: node.id,
    title: node.data.title || '',
    url: playableUrl,
    posterUrl:
      modality === 'video'
        ? resolveNodePosterUrl(node)
        : modality === 'image'
          ? (node.data.output?.thumbnail_url || node.data.output?.url || '')
          : '',
    durationSec: modality === 'image' ? 3.0 : estimateNodeDurationSec(node, measured),
    activeVersion:
      typeof node.data.output?.active_version === 'number' ? node.data.output.active_version : null,
    ratio: modality === 'video' || modality === 'image' ? resolveShotAspectRatio(node) : null,
    modality,
  };
}

function compareNodePosition(a: LumenMediaNode, b: LumenMediaNode): number {
  const dx = a.position.x - b.position.x;
  if (Math.abs(dx) > 24) return dx;
  const dy = a.position.y - b.position.y;
  if (Math.abs(dy) > 1) return dy;
  return a.id.localeCompare(b.id);
}

export function sortNodesByPosition<T extends LumenMediaNode>(list: T[]): T[] {
  return [...list].sort(compareNodePosition);
}

/**
 * Order video nodes along directed canvas edges (including transitive paths across intermediate nodes),
 * breaking ties by spatial position (position.x, position.y).
 */
export function orderVideoNodesTopologically(
  videoNodes: LumenMediaNode[],
  allEdges: LumenEdge[],
): LumenMediaNode[] {
  if (videoNodes.length <= 1) return [...videoNodes];

  const byId = new Map(videoNodes.map((n) => [n.id, n]));
  const videoIdSet = new Set(videoNodes.map((n) => n.id));

  const rawAdj = new Map<string, string[]>();
  for (const e of allEdges) {
    if (!e.source || !e.target || e.source === e.target) continue;
    const list = rawAdj.get(e.source) ?? [];
    list.push(e.target);
    rawAdj.set(e.source, list);
  }

  const dagAdj = new Map<string, Set<string>>();
  const inDeg = new Map<string, number>();
  for (const n of videoNodes) {
    dagAdj.set(n.id, new Set());
    inDeg.set(n.id, 0);
  }

  const canReachInDag = (fromId: string, targetId: string): boolean => {
    const seen = new Set<string>([fromId]);
    const stack = [fromId];
    while (stack.length > 0) {
      const cur = stack.pop()!;
      if (cur === targetId) return true;
      for (const nxt of dagAdj.get(cur) ?? []) {
        if (!seen.has(nxt)) {
          seen.add(nxt);
          stack.push(nxt);
        }
      }
    }
    return false;
  };

  const sortedCandidates = [...videoNodes].sort(compareNodePosition);
  for (const srcNode of sortedCandidates) {
    const visited = new Set<string>([srcNode.id]);
    const queue = [...(rawAdj.get(srcNode.id) ?? [])];
    while (queue.length > 0) {
      const cur = queue.shift()!;
      if (visited.has(cur)) continue;
      visited.add(cur);
      if (videoIdSet.has(cur) && cur !== srcNode.id) {
        if (!canReachInDag(cur, srcNode.id) && !dagAdj.get(srcNode.id)?.has(cur)) {
          dagAdj.get(srcNode.id)?.add(cur);
          inDeg.set(cur, (inDeg.get(cur) ?? 0) + 1);
        }
        continue;
      }
      for (const nxt of rawAdj.get(cur) ?? []) {
        if (!visited.has(nxt)) queue.push(nxt);
      }
    }
  }

  const ready = videoNodes.filter((n) => (inDeg.get(n.id) ?? 0) === 0).sort(compareNodePosition);
  const ordered: LumenMediaNode[] = [];
  const emitted = new Set<string>();

  while (ready.length > 0) {
    const cur = ready.shift()!;
    if (emitted.has(cur.id)) continue;
    emitted.add(cur.id);
    ordered.push(cur);

    let pushed = false;
    for (const nxtId of dagAdj.get(cur.id) ?? []) {
      const nextDeg = (inDeg.get(nxtId) ?? 1) - 1;
      inDeg.set(nxtId, nextDeg);
      if (nextDeg === 0 && !emitted.has(nxtId)) {
        const nxtNode = byId.get(nxtId);
        if (nxtNode) {
          ready.push(nxtNode);
          pushed = true;
        }
      }
    }
    if (pushed) ready.sort(compareNodePosition);
  }

  if (ordered.length < videoNodes.length) {
    ordered.push(...videoNodes.filter((n) => !emitted.has(n.id)).sort(compareNodePosition));
  }
  return ordered;
}

/** Probe media duration via a detached media element (metadata only). */
export function probeMediaDurationSec(
  url: string,
  kind: 'video' | 'audio',
  timeoutMs = 2500,
): Promise<number | null> {
  return new Promise((resolve) => {
    if (!url || typeof document === 'undefined') {
      resolve(null);
      return;
    }
    let settled = false;
    const el = document.createElement(kind);
    const finish = (val: number | null) => {
      if (settled) return;
      settled = true;
      window.clearTimeout(timer);
      el.onloadedmetadata = null;
      el.onerror = null;
      try {
        el.removeAttribute('src');
        el.load();
      } catch {
        // ignore
      }
      resolve(val);
    };
    const timer = window.setTimeout(() => finish(null), timeoutMs);
    el.preload = 'metadata';
    el.muted = true;
    el.onloadedmetadata = () => {
      const d = el.duration;
      finish(Number.isFinite(d) && d >= 0.05 ? d : null);
    };
    el.onerror = () => finish(null);
    el.src = url;
  });
}

export function captureOffscreenVideoPosterDataUrl(videoUrl: string): Promise<string | null> {
  return new Promise((resolve) => {
    let settled = false;
    let vid: HTMLVideoElement | null = null;
    const finish = (res: string | null) => {
      if (settled) return;
      settled = true;
      window.clearTimeout(timer);
      if (vid) {
        vid.onloadedmetadata = null;
        vid.onseeked = null;
        vid.onerror = null;
        try {
          vid.pause();
          vid.removeAttribute('src');
          vid.load();
        } catch {
          // ignore media cleanup error
        }
        vid = null;
      }
      resolve(res);
    };
    const timer = window.setTimeout(() => finish(null), 1600);
    try {
      const videoEl = document.createElement('video');
      vid = videoEl;
      videoEl.crossOrigin = 'anonymous';
      videoEl.muted = true;
      videoEl.playsInline = true;
      videoEl.preload = 'auto';
      videoEl.onloadedmetadata = () => {
        const dur = Number.isFinite(videoEl.duration) && videoEl.duration > 0 ? videoEl.duration : 1;
        try {
          videoEl.currentTime = Math.min(0.12, dur * 0.15);
        } catch {
          finish(null);
        }
      };
      videoEl.onseeked = () => {
        try {
          const vw = videoEl.videoWidth || 640;
          const vh = videoEl.videoHeight || 360;
          const scale = Math.min(1, 640 / Math.max(vw, 1));
          const cvs = document.createElement('canvas');
          cvs.width = Math.max(32, Math.round(vw * scale));
          cvs.height = Math.max(18, Math.round(vh * scale));
          const ctx = cvs.getContext('2d');
          if (!ctx) {
            finish(null);
            return;
          }
          ctx.drawImage(videoEl, 0, 0, cvs.width, cvs.height);
          finish(cvs.toDataURL('image/jpeg', 0.86));
        } catch {
          finish(null);
        }
      };
      videoEl.onerror = () => finish(null);
      videoEl.src = resolveAbsoluteAssetUrl(videoUrl);
    } catch {
      finish(null);
    }
  });
}

export function downloadTextFile(filename: string, text: string, mime = 'text/plain;charset=utf-8'): void {
  const blob = new Blob([text], { type: mime });
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  a.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), 1500);
}

export function sanitizeFileBase(raw: string, fallback = '成片'): string {
  return raw.replace(/[\\/:*?"<>|]/g, '_').trim() || fallback;
}
