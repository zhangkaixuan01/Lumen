import { draftKey, readDraft, saveDraft } from '@/store/tabDrafts';
import { useCanvasStore } from '@/store/useCanvasStore';
import type { AudioPurpose } from '@/config/models/catalog';

// Keep only creative parameters. References, credentials and model-specific
// URLs must not follow a draft onto another model or into session storage.
const fields = [
  'voice_id', 'speaker_id', 'voice_clone_id', 'duration', 'speed_ratio', 'pitch', 'volume_ratio',
  'format', 'subtitles', 'emotion', 'target_language', 'dialogue_enhancement', 'is_instrumental', 'lyrics',
] as const;
type Params = Record<string, unknown>;
type Draft = { model: string; text: string; values: Params };

export function switchAudioDraft(
  nodeId: string, from: AudioPurpose, to: AudioPurpose, model: string, text: string,
  params: Params | undefined, nextModel: string,
) {
  const canvas = useCanvasStore.getState().activeCanvasId;
  const key = (purpose: AudioPurpose) => draftKey('sound', canvas, nodeId + '/' + purpose);
  const values: Params = {};
  for (const k of fields) {
    const v = params?.[k];
    if (typeof v === 'number' || typeof v === 'boolean' ||
        (typeof v === 'string' && !/^(?:https?|blob|data):/i.test(v))) values[k] = v;
  }
  saveDraft(key(from), { model, text, values });
  const prev = readDraft<Draft>(key(to));
  const compatible = prev?.model === nextModel;
  return {
    text: typeof prev?.text === 'string' ? prev.text : '',
    apply: (next: Params) => {
      const result = { ...next };
      for (const k of fields) {
        if (k !== 'format') delete result[k];
        if (compatible && prev?.values?.[k] !== undefined) result[k] = prev.values[k];
      }
      return result;
    },
    otherModel: prev && !compatible,
  };
}
