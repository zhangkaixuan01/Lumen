import { type AudioProviderKind } from './catalog';
import {
  isCosyVoiceAudioModel,
  isMiniMaxMusicModel,
  isMiniMaxSpeechModel,
  isQwen3TtsVcModel,
  isSeedAudio15Model,
  isVoiceCloneAudioModel,
  isVolcengineIcl20Model,
} from './names';
import { resolveCanonicalNodeModel } from './normalization';

export interface AudioModelCapabilities {
  provider: AudioProviderKind;
  isVoiceClone: boolean;
  supportsMusic: boolean;
  supportsSfx: boolean;
  supportsVoice: boolean;
  supportsDubbing: boolean;
  supportsSeparate: boolean;
  supportsVideoRef: boolean;
  supportsImageRef: boolean;
  supportsPresetVoices: boolean;
  maxAudioRefs: number;
  requiresSpeakerSlot: boolean;
  requiresDashscopeEndpoint: boolean;
  minRefDurationSec?: number;
  maxRefDurationSec?: number;
}

export function getAudioModelCapabilities(rawModel?: unknown): AudioModelCapabilities {
  const canonical = resolveCanonicalNodeModel('audio', rawModel);
  if (isMiniMaxSpeechModel(canonical)) {
    return {
      provider: 'minimax',
      isVoiceClone: false,
      supportsMusic: false,
      supportsSfx: false,
      supportsVoice: true,
      supportsDubbing: false,
      supportsSeparate: false,
      supportsVideoRef: false,
      supportsImageRef: false,
      supportsPresetVoices: true,
      maxAudioRefs: 0,
      requiresSpeakerSlot: false,
      requiresDashscopeEndpoint: false,
    };
  }
  if (isMiniMaxMusicModel(canonical)) {
    return {
      provider: 'minimax',
      isVoiceClone: false,
      supportsMusic: true,
      supportsSfx: false,
      supportsVoice: false,
      supportsDubbing: false,
      supportsSeparate: false,
      supportsVideoRef: false,
      supportsImageRef: false,
      supportsPresetVoices: false,
      maxAudioRefs: 0,
      requiresSpeakerSlot: false,
      requiresDashscopeEndpoint: false,
    };
  }
  if (isQwen3TtsVcModel(canonical) || isCosyVoiceAudioModel(canonical)) {
    return {
      provider: 'dashscope',
      isVoiceClone: true,
      supportsMusic: false,
      supportsSfx: false,
      supportsVoice: true,
      supportsDubbing: false,
      supportsSeparate: false,
      supportsVideoRef: false,
      supportsImageRef: false,
      supportsPresetVoices: false,
      maxAudioRefs: 1,
      requiresSpeakerSlot: false,
      requiresDashscopeEndpoint: false,
      minRefDurationSec: 3,
      maxRefDurationSec: 20,
    };
  }
  if (isVolcengineIcl20Model(canonical)) {
    return {
      provider: 'volcengine',
      isVoiceClone: true,
      supportsMusic: false,
      supportsSfx: false,
      supportsVoice: true,
      supportsDubbing: false,
      supportsSeparate: false,
      supportsVideoRef: false,
      supportsImageRef: false,
      supportsPresetVoices: false,
      maxAudioRefs: 1,
      requiresSpeakerSlot: true,
      requiresDashscopeEndpoint: false,
      minRefDurationSec: 3,
      maxRefDurationSec: 20,
    };
  }
  if (isSeedAudio15Model(canonical)) {
    return {
      provider: 'volcengine',
      isVoiceClone: false,
      supportsMusic: true,
      supportsSfx: true,
      supportsVoice: true,
      supportsDubbing: true,
      supportsSeparate: true,
      supportsVideoRef: true,
      supportsImageRef: true,
      supportsPresetVoices: true,
      maxAudioRefs: 6,
      requiresSpeakerSlot: false,
      requiresDashscopeEndpoint: false,
    };
  }
  return {
    provider: 'volcengine',
    isVoiceClone: false,
    supportsMusic: true,
    supportsSfx: true,
    supportsVoice: true,
    supportsDubbing: false,
    supportsSeparate: false,
    supportsVideoRef: false,
    supportsImageRef: true,
    supportsPresetVoices: true,
    maxAudioRefs: 3,
    requiresSpeakerSlot: false,
    requiresDashscopeEndpoint: false,
  };
}

export interface AudioVoiceOption {
  id: string;
  label: string;
  desc: string;
  provider?: 'volcengine' | 'minimax';
}

export const AUDIO_VOICE_OPTIONS: AudioVoiceOption[] = [
  { id: 'auto', label: '智能匹配音色', desc: '根据提示词自动选择最佳音色' },
  {
    id: 'zh_female_warm',
    label: '温柔女声 (Vivi 2.0)',
    desc: '自然亲切旁白与品牌叙述',
    provider: 'volcengine',
  },
  {
    id: 'zh_male_narration',
    label: '磁性男声 (云舟 2.0)',
    desc: '纪录片与电影感深沉解说',
    provider: 'volcengine',
  },
  {
    id: 'zh_youth_energetic',
    label: '活力青年 (小天 2.0)',
    desc: '节奏明快短视频与广告配音',
    provider: 'volcengine',
  },
  {
    id: 'zh_female_sweet',
    label: '甜美桃子 2.0',
    desc: '清新甜美角色与短视频配音',
    provider: 'volcengine',
  },
];

export const MINIMAX_AUDIO_VOICE_OPTIONS: AudioVoiceOption[] = [
  { id: 'auto', label: '智能匹配音色', desc: '默认选用温暖闺蜜自然中文声线' },
  {
    id: 'Chinese (Mandarin)_Warm_Bestie',
    label: '温暖闺蜜',
    desc: '亲切自然日常叙事与情感对白',
    provider: 'minimax',
  },
  {
    id: 'Chinese (Mandarin)_News_Anchor',
    label: '新闻女声',
    desc: '标准端庄资讯播报与正式旁白',
    provider: 'minimax',
  },
  {
    id: 'Chinese (Mandarin)_Reliable_Executive',
    label: '沉稳高管',
    desc: '成熟磁性商业解说与纪录片旁白',
    provider: 'minimax',
  },
  {
    id: 'Chinese (Mandarin)_Wise_Women',
    label: '知性女声',
    desc: '温和知性故事讲述与知识科普',
    provider: 'minimax',
  },
  {
    id: 'Chinese (Mandarin)_Gentle_Senior',
    label: '温柔学长',
    desc: '清澈柔和青年男声与角色对白',
    provider: 'minimax',
  },
  {
    id: 'male-qn-qingse',
    label: '青涩青年',
    desc: '阳光少年感角色与漫剧男主配音',
    provider: 'minimax',
  },
  {
    id: 'male-qn-jingying',
    label: '精英青年',
    desc: '干练清朗都市青年与广告旁白',
    provider: 'minimax',
  },
  {
    id: 'female-tianmei',
    label: '甜美女声',
    desc: '灵动甜美少女角色与短视频配音',
    provider: 'minimax',
  },
  {
    id: 'female-chengshu',
    label: '成熟御姐',
    desc: '气场饱满成熟女声与广播剧角色',
    provider: 'minimax',
  },
];

export const ALL_AUDIO_VOICE_OPTIONS: AudioVoiceOption[] = [
  ...AUDIO_VOICE_OPTIONS,
  ...MINIMAX_AUDIO_VOICE_OPTIONS.filter((v) => v.id !== 'auto'),
];

export function getVoiceOptionsForAudioModel(rawModel?: unknown): AudioVoiceOption[] {
  const canonical = resolveCanonicalNodeModel('audio', rawModel);
  if (isMiniMaxSpeechModel(canonical)) {
    return MINIMAX_AUDIO_VOICE_OPTIONS;
  }
  if (isMiniMaxMusicModel(canonical) || isVoiceCloneAudioModel(canonical)) {
    return [];
  }
  return AUDIO_VOICE_OPTIONS;
}

export function getVoicePresetProvider(voiceId?: unknown): 'volcengine' | 'minimax' | null {
  if (typeof voiceId !== 'string') return null;
  const trimmed = voiceId.trim();
  if (!trimmed || trimmed.toLowerCase() === 'auto') return null;
  const low = trimmed.toLowerCase();
  if (
    MINIMAX_AUDIO_VOICE_OPTIONS.some((v) => v.id !== 'auto' && v.id.toLowerCase() === low) ||
    trimmed.startsWith('Chinese (Mandarin)_') ||
    /^(?:male|female)-qn-/i.test(trimmed) ||
    /^(?:male|female)-(?:tianmei|chengshu|yujie|shaonv)/i.test(trimmed)
  ) {
    return 'minimax';
  }
  if (
    AUDIO_VOICE_OPTIONS.some((v) => v.id !== 'auto' && v.id.toLowerCase() === low) ||
    /^zh_(?:female|male|youth)_/i.test(trimmed) ||
    low.startsWith('speaker://')
  ) {
    return 'volcengine';
  }
  return null;
}

// Both Seed versions accept the built-in aliases and their resolved speaker IDs.
// Arbitrary speaker IDs and reference URIs are specific to their source model.
const sharedSeedSpeakers = new Set([
  ...AUDIO_VOICE_OPTIONS.map(({ id }) => id),
  'zh_female_vv_uranus_bigtts', 'zh_male_m191_uranus_bigtts',
  'zh_male_taocheng_uranus_bigtts', 'zh_female_tianmeitaozi_uranus_bigtts',
]);

export function shouldResetPresetVoice(voiceId: string, from: string | undefined, to: string): boolean {
  const voice = voiceId.trim();
  if (!voice || voice === 'auto') return false;
  const provider = getVoicePresetProvider(voice);
  if (provider && provider !== getAudioModelCapabilities(to).provider) return true;
  if (!from) return false;
  const previous = resolveCanonicalNodeModel('audio', from);
  const next = resolveCanonicalNodeModel('audio', to);
  if (previous === next) return false;
  if (getAudioModelCapabilities(previous).provider !== getAudioModelCapabilities(next).provider) {
    return !provider;
  }
  const seedPair = (previous === 'volcengine:seed-audio-1.0' && isSeedAudio15Model(next)) ||
    (next === 'volcengine:seed-audio-1.0' && isSeedAudio15Model(previous));
  return seedPair && !sharedSeedSpeakers.has(voice);
}
