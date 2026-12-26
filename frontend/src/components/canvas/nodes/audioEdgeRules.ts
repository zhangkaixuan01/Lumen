import { type AudioPurpose } from '@/config/models/catalog';
import {
  isMiniMaxMusicModel,
  isMiniMaxSpeechModel,
  isSeedAudio15Model,
  isVoiceCloneAudioModel,
} from '@/config/models/names';
import { isDerivedEdge } from '@/lib/edgeMetadata';
import { MAX_AUDIO_REFS_FOR_AUDIO_CLONE, MAX_AUDIO_REFS_FOR_VOICE_CLONE } from '@/lib/mediaParams';
import type { LumenEdge, LumenNode } from '@/types/canvas';

function limitsForSwitch(model: string, purpose: AudioPurpose) {
  const none = { audio: 0, video: 0, image: 0 };
  if (isMiniMaxMusicModel(model) || isMiniMaxSpeechModel(model)) return none;
  if (isVoiceCloneAudioModel(model)) return { ...none, audio: MAX_AUDIO_REFS_FOR_VOICE_CLONE };
  if (isSeedAudio15Model(model)) {
    if (purpose === 'dubbing') return { ...none, video: 1 };
    if (purpose === 'separate') return { ...none, audio: 1 };
    // Ordinary 1.5 generation keeps the references already accepted by the connection validator.
    return null;
  }
  return purpose === 'voice'
    ? { ...none, audio: MAX_AUDIO_REFS_FOR_AUDIO_CLONE }
    : { ...none, image: Infinity };
}

const labels = { audio: '音频', video: '视频', image: '图片' };

export function planAudioEdges(
  id: string, model: string, purpose: AudioPurpose,
  nodes: readonly LumenNode[], edges: readonly LumenEdge[],
) {
  const toRemoveIds: string[] = [];
  const removedKinds = new Set<string>();
  const limits = limitsForSwitch(model, purpose);
  if (!limits) return { toRemoveIds, removedKinds };
  const counts = { audio: 0, video: 0, image: 0 };
  const byId = new Map(nodes.map(n => [n.id, n]));
  for (const edge of edges) {
    if (edge.target !== id || isDerivedEdge(edge)) continue;
    const src = byId.get(edge.source);
    if (src?.type !== 'mediaNode') continue;
    const kind = src.data.modality;
    if (kind !== 'audio' && kind !== 'video' && kind !== 'image') continue;
    if (++counts[kind] <= limits[kind]) continue;
    toRemoveIds.push(edge.id);
    removedKinds.add((limits[kind] ? '多余' : '') + labels[kind]);
  }
  return { toRemoveIds, removedKinds };
}
