import {
  ALL_AUDIO_VOICE_OPTIONS,
  getAudioModelCapabilities,
  getVoicePresetProvider,
} from '@/config/models/audio';
import {
  type AudioDialogueEnhancement,
  type AudioFormat,
  type AudioPurpose,
} from '@/config/models/catalog';
import {
  isCosyVoiceAudioModel,
  isMiniMaxMusicModel,
  isMiniMaxSpeechModel,
  isQwen3TtsVcModel,
  isSeedAudio15Model,
  isVoiceCloneAudioModel,
  isVolcengineIcl20Model,
} from '@/config/models/names';
import { type MinimaxSpeechEmotion } from '@/config/models/options';
import { MAX_AUDIO_REFS_FOR_AUDIO_CLONE, MAX_AUDIO_REFS_FOR_VOICE_CLONE } from '@/lib/mediaParams';
import { isPurposeSupportedByAudioCaps, pickDefaultPurposeForAudioCaps } from './audioNodeRules';

export function formatSpeechRate(rate: number): string {
  return (Number.isFinite(rate) ? rate : 1).toFixed(2).replace(/0$/, '') + 'x';
}

type Params = Record<string, unknown>;

export interface AudioInputSnapshot {
  selectedModel: string;
  purpose: AudioPurpose;
  voiceId: string;
  voiceCloneId: string;
  speakerSlotId: string;
  audioFormat: AudioFormat;
  includeVideo: boolean;
  speedRatio: number;
  pitch: number;
  volumeRatio: number;
  subtitlesOn: boolean;
  targetLanguage: string;
  dialogueEnhancement: AudioDialogueEnhancement;
  emotion: MinimaxSpeechEmotion;
  isInstrumental: boolean;
  lyrics: string;
  isVoiceLockedByImage: boolean;
  hasUpstreamVideoRef: boolean;
  dubbingConfig: Readonly<Params> | null;
}

export interface AudioChange {
  base?: Readonly<Params>;
  nextModel?: string;
  nextPurpose?: AudioPurpose;
  nextVoice?: string;
  nextVoiceCloneId?: string | null;
  nextVoiceRefAudioUrl?: string | null;
  nextSpeakerId?: string | null;
  nextFormat?: AudioFormat;
  nextSpeed?: number;
  nextPitch?: number;
  nextVolume?: number;
  nextSubtitles?: boolean;
  nextLang?: string;
  nextEnh?: AudioDialogueEnhancement;
  nextIncludeVideo?: boolean;
  nextEmotion?: MinimaxSpeechEmotion;
  nextIsInstrumental?: boolean;
  nextLyrics?: string;
  liveHasVideoRef?: boolean;
  liveHasImageRef?: boolean;
}

interface AudioPlan {
  params: Params;
  dubbingCache: { kind: 'keep' } | { kind: 'replace'; value: Params };
}

type TaskType = 'dubbing' | 'separate' | 'generate';

interface Target {
  model: string;
  purpose: AudioPurpose;
  task: TaskType;
  seed15: boolean;
  clone: boolean;
  textOnly: boolean;
}

// Only change the plan's fresh top-level object, never the source arrays.
function filterReferences(params: Params, target: Target) {
  const { seed15, clone, textOnly, task, purpose } = target;
  if (clone || !seed15 || task === 'separate') {
    delete params.reference_videos;
    delete params.reference_video_url;
  } else if (task === 'dubbing' && Array.isArray(params.reference_videos) && params.reference_videos.length > 1) {
    params.reference_videos = params.reference_videos.slice(0, 1);
  }

  if (clone || textOnly || (!seed15 && purpose === 'voice') || task !== 'generate') {
    delete params.reference_images;
    delete params.reference_image_url;
    delete params.image_url;
  }

  if (task === 'dubbing' || textOnly || (!seed15 && !clone && purpose !== 'voice')) {
    delete params.reference_audios;
    delete params.reference_audio_urls;
    delete params.reference_audio_url;
    return;
  }

  if (!clone && task !== 'separate' && (seed15 || purpose !== 'voice')) return;
  const limit = clone || task === 'separate'
    ? MAX_AUDIO_REFS_FOR_VOICE_CLONE
    : MAX_AUDIO_REFS_FOR_AUDIO_CLONE;
  for (const key of ['reference_audios', 'reference_audio_urls']) {
    const refs = params[key];
    if (Array.isArray(refs) && refs.length > limit) params[key] = refs.slice(0, limit);
  }
}

function applyClonedVoice(
  params: Params,
  model: string,
  input: Readonly<AudioInputSnapshot>,
  opts: Readonly<AudioChange>,
  voice: string,
) {
  // Undefined keeps the current binding. Null explicitly removes it.
  const clone = opts.nextVoiceCloneId === undefined ? input.voiceCloneId : opts.nextVoiceCloneId;
  const speaker = opts.nextSpeakerId === undefined ? input.speakerSlotId : opts.nextSpeakerId;
  if (opts.nextVoiceRefAudioUrl !== undefined) {
    if (opts.nextVoiceRefAudioUrl) params.voice_reference_audio_url = opts.nextVoiceRefAudioUrl;
    else delete params.voice_reference_audio_url;
  }
  if (clone) {
    params.voice_clone_id = clone;
    delete params.speaker_id;
    delete params.voice_id;
    return;
  }
  delete params.voice_clone_id;
  if (isVolcengineIcl20Model(model) && speaker) {
    params.speaker_id = speaker;
    delete params.voice_id;
    return;
  }
  delete params.speaker_id;
  const isBuiltinPreset = ALL_AUDIO_VOICE_OPTIONS.some((o) => o.id === voice);
  if (voice && !isBuiltinPreset && voice !== 'auto') params.voice_id = voice;
  else delete params.voice_id;
}

function applyVoice(
  params: Params,
  target: Target,
  input: Readonly<AudioInputSnapshot>,
  opts: Readonly<AudioChange>,
  voice: string,
  isRun: boolean,
) {
  const noVoice = target.purpose === 'music' || target.purpose === 'sfx';
  if (
    isRun || target.clone || noVoice || !voice || voice === 'auto' ||
    input.isVoiceLockedByImage || opts.liveHasImageRef || opts.nextVoice !== undefined
  ) {
    delete params.voice_type;
    delete params.speaker;
    delete params.voice;
  }

  if (target.clone) {
    applyClonedVoice(params, target.model, input, opts, voice);
    return;
  }
  delete params.voice_clone_id;
  delete params.speaker_id;
  delete params.voice_reference_audio_url;
  if (isRun) {
    const imageDriven = target.seed15 && target.task === 'generate' && opts.liveHasImageRef;
    if (!imageDriven && target.purpose === 'voice' && voice && voice !== 'auto') {
      params.voice_id = voice;
    }
  } else if (noVoice) {
    delete params.voice_id;
  } else {
    params.voice_id = voice;
  }
}

export function planAudioParams(
  input: Readonly<AudioInputSnapshot>,
  opts: Readonly<AudioChange>,
  mode: 'edit' | 'run',
): AudioPlan {
  const isRun = mode === 'run';
  const targetModel = opts.nextModel ?? input.selectedModel;
  const nextCaps = getAudioModelCapabilities(targetModel);
  const isNext15 = isSeedAudio15Model(targetModel);
  const isNextVoiceClone = isVoiceCloneAudioModel(targetModel);
  const isNextMiniMaxSpeech = isMiniMaxSpeechModel(targetModel);
  const isNextMiniMaxMusic = isMiniMaxMusicModel(targetModel);
  const rawNextPurpose = opts.nextPurpose ?? input.purpose;
  const effPurpose: AudioPurpose = isNextVoiceClone
    ? 'voice'
    : isPurposeSupportedByAudioCaps(rawNextPurpose, nextCaps)
      ? rawNextPurpose
      : pickDefaultPurposeForAudioCaps(nextCaps, isNext15);
  const effTaskType: TaskType =
    isNext15 && effPurpose === 'dubbing'
      ? 'dubbing'
      : isNext15 && effPurpose === 'separate'
        ? 'separate'
        : 'generate';
  const rawEffVoice = opts.nextVoice ?? input.voiceId;
  const effVoiceProvider =
    rawEffVoice && rawEffVoice !== 'auto' ? getVoicePresetProvider(rawEffVoice) : null;
  const effVoice =
    !isNextVoiceClone && effVoiceProvider && effVoiceProvider !== nextCaps.provider
      ? 'auto'
      : rawEffVoice;
  const rawEffFormat = opts.nextFormat ?? input.audioFormat;
  const effFormat: AudioFormat = isQwen3TtsVcModel(targetModel)
    ? 'wav'
    : isNextMiniMaxMusic
      ? 'mp3'
      : (isCosyVoiceAudioModel(targetModel) || isNextMiniMaxSpeech) && rawEffFormat === 'ogg_opus'
        ? 'wav'
        : rawEffFormat;
  const effIncludeVideo = opts.nextIncludeVideo ?? input.includeVideo;
  const lockSpeed =
    isRun &&
    isNext15 &&
    effTaskType === 'generate' &&
    Boolean(opts.liveHasVideoRef) &&
    effIncludeVideo;
  const effSpeed = lockSpeed ? 1.0 : (opts.nextSpeed ?? input.speedRatio);
  const effPitch = opts.nextPitch ?? input.pitch;
  const effVolume = opts.nextVolume ?? input.volumeRatio;
  const effSubtitles =
    effTaskType === 'separate' ? false : (opts.nextSubtitles ?? input.subtitlesOn);
  const effLang = opts.nextLang ?? input.targetLanguage;
  const effEnh = opts.nextEnh ?? input.dialogueEnhancement;
  const effEmotion = opts.nextEmotion ?? input.emotion;
  const effIsInstrumental = opts.nextIsInstrumental ?? input.isInstrumental;
  const effLyrics = opts.nextLyrics !== undefined ? opts.nextLyrics : input.lyrics;

  const baseDubbingCfg =
    opts.base?.dubbing_config &&
    typeof opts.base.dubbing_config === 'object' &&
    !Array.isArray(opts.base.dubbing_config)
      ? (opts.base.dubbing_config as Record<string, unknown>)
      : null;
  const prevDubbingCfg = baseDubbingCfg ?? input.dubbingConfig;
  let dubbingCache: AudioPlan['dubbingCache'] =
    baseDubbingCfg && Object.keys(baseDubbingCfg).length > 0
      ? { kind: 'replace', value: { ...baseDubbingCfg } }
      : { kind: 'keep' };

  const nextParams: Record<string, unknown> = { ...(opts.base ?? {}) };
  delete nextParams.target_language;
  delete nextParams.dialogue_enhancement;
  delete nextParams.dubbing_config;
  delete nextParams.include_video;
  delete nextParams.audio_task_type;
  delete nextParams.confirm_overwrite;
  if (isRun) delete nextParams.voice_id;

  nextParams.purpose = effPurpose;
  nextParams.audio_task_type = effTaskType;
  nextParams.format = effFormat;
  nextParams.speed_ratio = effSpeed;
  nextParams.pitch = effPitch;
  nextParams.volume_ratio = effVolume;
  nextParams.subtitles = effSubtitles;

  const target: Target = {
    model: targetModel, purpose: effPurpose, task: effTaskType,
    seed15: isNext15, clone: isNextVoiceClone, textOnly: isNextMiniMaxMusic || isNextMiniMaxSpeech,
  };
  filterReferences(nextParams, target);
  applyVoice(nextParams, target, input, opts, effVoice, isRun);
  if (isRun) {
    nextParams.is_uploaded = false;
  }

  const effectiveHasVideoRef =
    opts.liveHasVideoRef !== undefined ? opts.liveHasVideoRef : input.hasUpstreamVideoRef;
  if (
    isNext15 &&
    (effTaskType === 'dubbing' || (effTaskType !== 'separate' && effectiveHasVideoRef))
  ) {
    nextParams.include_video = effIncludeVideo;
  }

  if (effTaskType === 'dubbing') {
    nextParams.target_language = effLang;
    nextParams.dialogue_enhancement = effEnh;
    const mergedDubCfg = {
      ...(prevDubbingCfg ?? {}),
      target_language: effLang,
      dialogue_enhancement: effEnh,
    };
    dubbingCache = { kind: 'replace', value: mergedDubCfg };
    nextParams.dubbing_config = mergedDubCfg;
  }

  if (isNextMiniMaxSpeech && effEmotion && effEmotion !== 'auto') {
    nextParams.emotion = effEmotion;
  } else {
    delete nextParams.emotion;
  }

  if (isNextMiniMaxMusic) {
    nextParams.is_instrumental = Boolean(effIsInstrumental);
    if (!effIsInstrumental && effLyrics.trim()) {
      nextParams.lyrics = effLyrics;
    } else {
      delete nextParams.lyrics;
    }
  } else {
    delete nextParams.is_instrumental;
    delete nextParams.lyrics;
  }

  return { params: nextParams, dubbingCache };
}
