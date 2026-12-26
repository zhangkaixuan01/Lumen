import { expect, it } from 'vitest';
import { planAudioParams, type AudioInputSnapshot } from '@/components/canvas/nodes/audioParams';

const input: AudioInputSnapshot = Object.freeze({
  selectedModel: 'volcengine:doubao-seed-audio-1-5-261128',
  purpose: 'voice',
  voiceId: 'custom',
  voiceCloneId: 'old-clone',
  speakerSlotId: 'slot',
  audioFormat: 'ogg_opus',
  includeVideo: true,
  speedRatio: 1.4,
  pitch: 0,
  volumeRatio: 1,
  subtitlesOn: true,
  targetLanguage: 'en',
  dialogueEnhancement: 'high',
  emotion: 'happy',
  isInstrumental: false,
  lyrics: ' current lyrics ',
  isVoiceLockedByImage: false,
  hasUpstreamVideoRef: true,
  dubbingConfig: Object.freeze({ previous: true }),
});
const refs = Object.freeze(['a', 'b', 'c', 'd']);
const base = Object.freeze({
  confirm_overwrite: true, is_uploaded: true, custom: undefined,
  reference_audios: refs, reference_audio_urls: refs, reference_videos: refs, reference_images: refs,
  voice_reference_audio_url: 'prior', voice_id: 'stale', speaker: 'stale',
});

it('keeps dubbing extras through a music round trip without mutating a prior edit', () => {
  const original = Object.freeze({ speaker_map: 'kept', target_language: 'zh' });
  const music = planAudioParams(input, {
    base: Object.freeze({ ...base, dubbing_config: original }),
    nextModel: 'minimax:music-3.0', nextPurpose: 'music',
  }, 'edit');
  expect(music.params).toMatchObject({ format: 'mp3', lyrics: input.lyrics, is_instrumental: false });
  expect(music.params).not.toHaveProperty('dubbing_config');
  expect(music.params).not.toHaveProperty('reference_audios');
  expect(music.dubbingCache).toEqual({ kind: 'replace', value: original });
  if (music.dubbingCache.kind !== 'replace') throw Error('missing cache');
  expect(music.dubbingCache.value).not.toBe(original);
  const dub = planAudioParams(
    { ...input, dubbingConfig: music.dubbingCache.value },
    { base: music.params, nextPurpose: 'dubbing', nextEnh: 'low' }, 'edit',
  );
  const config = { speaker_map: 'kept', target_language: 'en', dialogue_enhancement: 'low' };
  expect(dub.params.dubbing_config).toStrictEqual(config);
  expect(dub.dubbingCache).toStrictEqual({ kind: 'replace', value: config });
  expect(dub.params).not.toHaveProperty('lyrics');
  expect(planAudioParams(input, { base, nextPurpose: 'dubbing' }, 'run').params.reference_videos).toEqual(['a']);
});

it('keeps edit fields separate from the run and never persists overwrite confirmation', () => {
  const change = Object.freeze({ base, liveHasImageRef: true, liveHasVideoRef: true });
  const edit = planAudioParams(input, change, 'edit');
  const run = planAudioParams(input, change, 'run');
  expect(edit.params).toMatchObject({ is_uploaded: true, voice_id: 'custom', speed_ratio: 1.4 });
  expect(run.params).toMatchObject({ is_uploaded: false, speed_ratio: 1, include_video: true });
  expect(run.params).not.toHaveProperty('voice_id');
  for (const result of [edit, run]) {
    expect(result.params).not.toHaveProperty('confirm_overwrite');
    expect(result.params).toHaveProperty('custom', undefined);
    expect(result.dubbingCache.kind).toBe('keep');
  }
});

it('distinguishes a cleared clone, a slot and an omitted voice reference', () => {
  const change = { base, nextModel: 'volcengine:seed-icl-2.0' };
  const clone = planAudioParams(input, change, 'run').params;
  expect(clone).toMatchObject({
    voice_clone_id: 'old-clone', voice_reference_audio_url: 'prior',
    reference_audios: ['a'], reference_audio_urls: ['a'],
  });
  expect(clone).not.toHaveProperty('speaker_id');
  const slot = planAudioParams(input, { ...change, nextVoiceCloneId: null, nextVoiceRefAudioUrl: null }, 'edit').params;
  expect(slot.speaker_id).toBe('slot');
  expect(slot).not.toHaveProperty('voice_clone_id');
  expect(slot).not.toHaveProperty('voice_reference_audio_url');
  const custom = planAudioParams(input, { ...change, nextVoiceCloneId: null, nextSpeakerId: null }, 'run').params;
  expect(custom.voice_id).toBe('custom');
});

it('drops incompatible options when the task or model changes', () => {
  const separate = planAudioParams(input, { base, nextPurpose: 'separate' }, 'run').params;
  expect(separate).toMatchObject({ subtitles: false, reference_audios: ['a'] });
  expect(separate).not.toHaveProperty('reference_videos');
  const music = planAudioParams(input, {
    base: { lyrics: 'stale' }, nextModel: 'minimax:music-3.0', nextIsInstrumental: true,
  }, 'edit');
  expect(music.params).not.toHaveProperty('lyrics');
  const speech = planAudioParams(input, { base, nextModel: 'minimax:speech-2.8-hd' }, 'run').params;
  expect(speech).toMatchObject({ format: 'wav', emotion: 'happy' });
  expect(speech).not.toHaveProperty('reference_images');
});
