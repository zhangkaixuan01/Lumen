import { isDerivedEdge, type VideoRefCounts } from '@/lib/connectionValidator';
import { inferImageMimeFromUrl } from '@/lib/mediaParams';
import type { LumenNode, LumenEdge, NodeModality } from '@/types/canvas';

export function approvalReferences(canvasNodes: LumenNode[], canvasEdges: LumenEdge[]) {
  const modalityByNodeId = new Map<string, NodeModality>();
  const durationByNodeId = new Map<string, number>();
  const videoSources = new Map<string, Set<string>>();
  const driveSeconds = new Map<string, number>();
  const imageMimeByNodeId = new Map<string, string>();
  for (const n of canvasNodes) {
    if (n.type === 'mediaNode' && !n.hidden) {
      modalityByNodeId.set(n.id, n.data.modality);
      if (n.data.modality === 'video' || n.data.modality === 'audio') {
        const raw = Number(n.data.output?.duration);
        if (Number.isFinite(raw) && raw > 0) durationByNodeId.set(n.id, raw > 3600 ? raw / 1000 : raw);
      } else if (n.data.modality === 'image') {
        const mime =
          String(n.data.output?.mime_type ?? '').trim().toLowerCase() ||
          inferImageMimeFromUrl(n.data.output?.url || n.data.output?.thumbnail_url) ||
          '';
        if (mime) imageMimeByNodeId.set(n.id, mime);
      }
    }
  }
  const videoTargets = new Set<string>();
  const imageTargets = new Set<string>();
  const audioCounts = new Map<string, number>();
  const countsByTarget = new Map<string, VideoRefCounts>();
  const imgMimeByTarget = new Map<string, string>();
  for (const e of canvasEdges) {
    if (isDerivedEdge(e)) continue;
    const srcMod = modalityByNodeId.get(e.source);
    if (!srcMod) continue;
    const slot = String(e.data?.slot ?? '').trim().toLowerCase();
    const isKeyframeVideoEdge =
      srcMod === 'video' && ['first_frame', 'last_frame', 'start_frame', 'end_frame'].includes(slot);
    if (srcMod === 'video' && !isKeyframeVideoEdge) {
      videoTargets.add(e.target);
      const sources = videoSources.get(e.target) ?? new Set<string>();
      sources.add(e.source);
      videoSources.set(e.target, sources);
    } else if (srcMod === 'image' || isKeyframeVideoEdge) {
      imageTargets.add(e.target);
      if (!imgMimeByTarget.has(e.target) && srcMod === 'image') {
        const srcMime = imageMimeByNodeId.get(e.source);
        if (srcMime) imgMimeByTarget.set(e.target, srcMime);
      }
    } else if (srcMod === 'audio') {
      audioCounts.set(e.target, (audioCounts.get(e.target) ?? 0) + 1);
      if (['audio_drive', 'audio', 'ref_audio', 'reference_audio'].includes(slot)) {
        driveSeconds.set(e.target, Math.max(driveSeconds.get(e.target) ?? 0, durationByNodeId.get(e.source) ?? 0));
      }
    }
    if (srcMod === 'image' || srcMod === 'video' || srcMod === 'audio') {
      let cur = countsByTarget.get(e.target);
      if (!cur) {
        cur = { images: 0, videos: 0, audios: 0 };
        countsByTarget.set(e.target, cur);
      }
      if (srcMod === 'image' || isKeyframeVideoEdge) cur.images += 1;
      else if (srcMod === 'video') cur.videos += 1;
      else if (srcMod === 'audio') cur.audios += 1;
    }
  }
  // Keep derived billing fields separate from node/task parameters.
  const videoQuoteByTargetId = new Map<string, {
    video_input?: true; reference_video_duration?: number; audio_drive_duration?: number;
  }>();
  for (const [id, sources] of videoSources) {
    const seconds = Array.from(sources, key => durationByNodeId.get(key) ?? 0);
    videoQuoteByTargetId.set(id, seconds.every(s => s > 0)
      ? { video_input: true, reference_video_duration: seconds.reduce((a, b) => a + b, 0) }
      : { video_input: true });
  }
  for (const [id, duration] of driveSeconds) {
    videoQuoteByTargetId.set(id, { ...videoQuoteByTargetId.get(id), audio_drive_duration: duration });
  }
  return {
    videoQuoteByTargetId,
    videoInputTargetIds: videoTargets,
    imageInputTargetIds: imageTargets,
    audioInputCountByTargetId: audioCounts,
    upstreamRefCountsByTargetId: countsByTarget,
    upstreamImageMimeByTargetId: imgMimeByTarget,
  };
}
