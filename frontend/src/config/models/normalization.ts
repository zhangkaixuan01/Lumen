import { AUDIO_MODELS, IMAGE_MODELS, TEXT_MODELS, VIDEO_MODELS } from './catalog';
import {
  isCosyVoiceV3FlashModel,
  isCosyVoiceV3PlusModel,
  isDoubaoSeedEvolvingModel,
  isKling45VideoModel,
  isKlingOmniVideoModel,
  isKlingVideoModel,
  isMiniMaxH3Model,
  isMiniMaxHailuo23FastModel,
  isMiniMaxHailuo23Model,
  isMiniMaxM4Model,
  isMiniMaxMusicModel,
  isMiniMaxSpeechHdModel,
  isMiniMaxSpeechTurboModel,
  isQwen38OmniFlashModel,
  isQwen3TtsVcModel,
  isQwenImage30ProModel,
  isSeedAudio15Model,
  isSeedance26Model,
  isSeedream50FlashModel,
  isSeedream50ProModel,
  isVolcengineIcl20Model,
  isWan22S2vModel,
  isWan27ImageProModel,
  isWan30VideoModel,
} from './names';

export type NodeModalityKey = 'text' | 'image' | 'video' | 'audio';

export const NODE_MODEL_LISTS: Record<NodeModalityKey, readonly { id: string; label: string }[]> = {
  image: IMAGE_MODELS,
  video: VIDEO_MODELS,
  audio: AUDIO_MODELS,
  text: TEXT_MODELS,
};

const NODE_MODEL_SHORTHANDS: Record<NodeModalityKey, Record<string, string>> = {
  image: {
    flash: 'volcengine:doubao-seedream-5-0-flash',
    lite: 'volcengine:doubao-seedream-5-0-flash',
    fast: 'volcengine:doubao-seedream-5-0-flash',
    'seedream-flash': 'volcengine:doubao-seedream-5-0-flash',
    'seedream-5.0-flash': 'volcengine:doubao-seedream-5-0-flash',
    'seedream-5-0-flash': 'volcengine:doubao-seedream-5-0-flash',
    'doubao-seedream-5.0-flash': 'volcengine:doubao-seedream-5-0-flash',
    'doubao-seedream-5-0-flash-260915': 'volcengine:doubao-seedream-5-0-flash',
    'volcengine:doubao-seedream-5-0-flash-260915': 'volcengine:doubao-seedream-5-0-flash',
    pro: 'volcengine:doubao-seedream-5-0-pro',
    'seedream-pro': 'volcengine:doubao-seedream-5-0-pro',
    'seedream-5.0-pro': 'volcengine:doubao-seedream-5-0-pro',
    'seedream-5-0-pro': 'volcengine:doubao-seedream-5-0-pro',
    'doubao-seedream-5.0-pro': 'volcengine:doubao-seedream-5-0-pro',
    'doubao-seedream-5-0-pro-260628': 'volcengine:doubao-seedream-5-0-pro',
    'volcengine:doubao-seedream-5-0-pro-260628': 'volcengine:doubao-seedream-5-0-pro',
    seedream: 'volcengine:doubao-seedream-5-5-261028',
    'seedream-5.5': 'volcengine:doubao-seedream-5-5-261028',
    'seedream-5-5': 'volcengine:doubao-seedream-5-5-261028',
    'qwen-image-3.0-pro': 'dashscope:qwen-image-3.0-pro',
    'qwen-image-3-0-pro': 'dashscope:qwen-image-3.0-pro',
    'qwen-image-3.0': 'dashscope:qwen-image-3.0-pro',
    'qwen-image-3': 'dashscope:qwen-image-3.0-pro',
    'qwen-image': 'dashscope:qwen-image-3.0-pro',
    'qwenimage-3.0-pro': 'dashscope:qwen-image-3.0-pro',
    'bailian:qwen-image-3.0-pro': 'dashscope:qwen-image-3.0-pro',
    'wan2.7-image-pro': 'dashscope:wan2.7-image-pro',
    'wan-2.7-image-pro': 'dashscope:wan2.7-image-pro',
    'wan2-7-image-pro': 'dashscope:wan2.7-image-pro',
    'wan-2-7-image-pro': 'dashscope:wan2.7-image-pro',
    'wan2.7-image': 'dashscope:wan2.7-image-pro',
    'wan2.7': 'dashscope:wan2.7-image-pro',
    'wan-2.7': 'dashscope:wan2.7-image-pro',
    'wan27-image-pro': 'dashscope:wan2.7-image-pro',
    'bailian:wan2.7-image-pro': 'dashscope:wan2.7-image-pro',
  },
  video: {
    flash: 'volcengine:doubao-seedance-2-5-flash',
    lite: 'volcengine:doubao-seedance-2-5-flash',
    fast: 'volcengine:doubao-seedance-2-5-flash',
    'seedance-flash': 'volcengine:doubao-seedance-2-5-flash',
    'seedance-2.5-flash': 'volcengine:doubao-seedance-2-5-flash',
    'seedance-2-5-flash': 'volcengine:doubao-seedance-2-5-flash',
    'doubao-seedance-2.5-flash': 'volcengine:doubao-seedance-2-5-flash',
    'doubao-seedance-2-5-flash-261115': 'volcengine:doubao-seedance-2-5-flash',
    'volcengine:doubao-seedance-2-5-flash-261115': 'volcengine:doubao-seedance-2-5-flash',
    pro: 'volcengine:doubao-seedance-2-5-260628',
    seedance: 'volcengine:doubao-seedance-2-5-260628',
    'seedance-2.5': 'volcengine:doubao-seedance-2-5-260628',
    'seedance-2-5': 'volcengine:doubao-seedance-2-5-260628',
    'seedance-2.6': 'volcengine:doubao-seedance-2-6-261215',
    'seedance-2-6': 'volcengine:doubao-seedance-2-6-261215',
    'seedance2.6': 'volcengine:doubao-seedance-2-6-261215',
    seedance26: 'volcengine:doubao-seedance-2-6-261215',
    'doubao-seedance-2.6': 'volcengine:doubao-seedance-2-6-261215',
    'doubao-seedance-2-6': 'volcengine:doubao-seedance-2-6-261215',
    'doubao-seedance-2-6-261215': 'volcengine:doubao-seedance-2-6-261215',
    'volcengine:seedance-2.6': 'volcengine:doubao-seedance-2-6-261215',
    'volcengine:doubao-seedance-2-6': 'volcengine:doubao-seedance-2-6-261215',
    'seedance-2.0': 'volcengine:doubao-seedance-2-0',
    'seedance-2-0': 'volcengine:doubao-seedance-2-0',
    'doubao-seedance-2-0-260128': 'volcengine:doubao-seedance-2-0',
    'volcengine:doubao-seedance-2-0-260128': 'volcengine:doubao-seedance-2-0',
    happywan: 'dashscope:happywan',
    'happy-wan': 'dashscope:happywan',
    'bailian:happywan': 'dashscope:happywan',
    'happywan-prime': 'dashscope:happywan-prime',
    'happy-wan-prime': 'dashscope:happywan-prime',
    happywanprime: 'dashscope:happywan-prime',
    'bailian:happywan-prime': 'dashscope:happywan-prime',
    'wan3.0': 'dashscope:wan3.0-video',
    'wan-3.0': 'dashscope:wan3.0-video',
    'wan3-0': 'dashscope:wan3.0-video',
    'wan3.0-video': 'dashscope:wan3.0-video',
    'wan-3.0-video': 'dashscope:wan3.0-video',
    wan30: 'dashscope:wan3.0-video',
    'wan30-video': 'dashscope:wan3.0-video',
    'dashscope:wan3.0': 'dashscope:wan3.0-video',
    'bailian:wan3.0-video': 'dashscope:wan3.0-video',
    'wan3.0-prime': 'dashscope:wan3.0-video-prime',
    'wan-3.0-prime': 'dashscope:wan3.0-video-prime',
    'wan3.0-video-prime': 'dashscope:wan3.0-video-prime',
    'wan-3.0-video-prime': 'dashscope:wan3.0-video-prime',
    'wan30-prime': 'dashscope:wan3.0-video-prime',
    'wan30-video-prime': 'dashscope:wan3.0-video-prime',
    'dashscope:wan3.0-prime': 'dashscope:wan3.0-video-prime',
    'bailian:wan3.0-video-prime': 'dashscope:wan3.0-video-prime',
    'wan2.2-s2v': 'dashscope:wan2.2-s2v',
    'wan-2.2-s2v': 'dashscope:wan2.2-s2v',
    'wan2-2-s2v': 'dashscope:wan2.2-s2v',
    'wan22-s2v': 'dashscope:wan2.2-s2v',
    'wan-s2v': 'dashscope:wan2.2-s2v',
    s2v: 'dashscope:wan2.2-s2v',
    'bailian:wan2.2-s2v': 'dashscope:wan2.2-s2v',
    'minimax-h3': 'minimax:MiniMax-H3',
    'minimax:minimax-h3': 'minimax:MiniMax-H3',
    'hailuo-h3': 'minimax:MiniMax-H3',
    h3: 'minimax:MiniMax-H3',
    'hailuo:minimax-h3': 'minimax:MiniMax-H3',
    'hailuo-2.3': 'minimax:MiniMax-Hailuo-2.3',
    'hailuo-2-3': 'minimax:MiniMax-Hailuo-2.3',
    'hailuo2.3': 'minimax:MiniMax-Hailuo-2.3',
    hailuo23: 'minimax:MiniMax-Hailuo-2.3',
    'minimax-hailuo-2.3': 'minimax:MiniMax-Hailuo-2.3',
    'minimax-hailuo-2-3': 'minimax:MiniMax-Hailuo-2.3',
    'minimax:minimax-hailuo-2.3': 'minimax:MiniMax-Hailuo-2.3',
    'minimax:hailuo-2.3': 'minimax:MiniMax-Hailuo-2.3',
    'hailuo-2.3-fast': 'minimax:MiniMax-Hailuo-2.3-Fast',
    'hailuo-2-3-fast': 'minimax:MiniMax-Hailuo-2.3-Fast',
    'hailuo2.3-fast': 'minimax:MiniMax-Hailuo-2.3-Fast',
    'hailuo23-fast': 'minimax:MiniMax-Hailuo-2.3-Fast',
    'minimax-hailuo-2.3-fast': 'minimax:MiniMax-Hailuo-2.3-Fast',
    'minimax-hailuo-2-3-fast': 'minimax:MiniMax-Hailuo-2.3-Fast',
    'minimax:minimax-hailuo-2.3-fast': 'minimax:MiniMax-Hailuo-2.3-Fast',
    'minimax:hailuo-2.3-fast': 'minimax:MiniMax-Hailuo-2.3-Fast',
    'kling-3.0': 'kling:kling-v3',
    'kling-3-0': 'kling:kling-v3',
    'kling-3': 'kling:kling-v3',
    'kling3.0': 'kling:kling-v3',
    kling3: 'kling:kling-v3',
    'kling-v3': 'kling:kling-v3',
    'kling-v3.0': 'kling:kling-v3',
    'kling:kling-3.0': 'kling:kling-v3',
    'kling-v3-omni': 'kling:kling-v3-omni',
    'kling-v3.0-omni': 'kling:kling-v3-omni',
    'kling-3.0-omni': 'kling:kling-v3-omni',
    'kling-3-0-omni': 'kling:kling-v3-omni',
    'kling-3-omni': 'kling:kling-v3-omni',
    'kling3.0-omni': 'kling:kling-v3-omni',
    'kling-omni': 'kling:kling-v3-omni',
    'kling:kling-3.0-omni': 'kling:kling-v3-omni',
    'kling-4.5': 'kling:kling-4.5-preview',
    'kling-4-5': 'kling:kling-4.5-preview',
    'kling4.5': 'kling:kling-4.5-preview',
    kling45: 'kling:kling-4.5-preview',
    'kling-v4.5': 'kling:kling-4.5-preview',
    'kling-v4-5': 'kling:kling-4.5-preview',
    'kling-4.5-preview': 'kling:kling-4.5-preview',
    'kling-4-5-preview': 'kling:kling-4.5-preview',
    'kling:kling-4.5': 'kling:kling-4.5-preview',
  },
  audio: {
    flash: 'volcengine:seed-audio-1.0',
    'seed-audio': 'volcengine:seed-audio-1.0',
    'seed-audio-1.0': 'volcengine:seed-audio-1.0',
    'seed-audio-1.5': 'volcengine:doubao-seed-audio-1-5-261128',
    'seed-audio-1-5': 'volcengine:doubao-seed-audio-1-5-261128',
    seedaudio15: 'volcengine:doubao-seed-audio-1-5-261128',
    'seedaudio1.5': 'volcengine:doubao-seed-audio-1-5-261128',
    'seedaudio-1-5': 'volcengine:doubao-seed-audio-1-5-261128',
    'seedaudio-1.5': 'volcengine:doubao-seed-audio-1-5-261128',
    'doubao-seed-audio-1-5': 'volcengine:doubao-seed-audio-1-5-261128',
    'doubao-seed-audio-1.5': 'volcengine:doubao-seed-audio-1-5-261128',
    'audio-1.5': 'volcengine:doubao-seed-audio-1-5-261128',
    'audio-1-5': 'volcengine:doubao-seed-audio-1-5-261128',
    '1.5': 'volcengine:doubao-seed-audio-1-5-261128',
    '1-5': 'volcengine:doubao-seed-audio-1-5-261128',
    'qwen3-tts-vc': 'dashscope:qwen3-tts-vc-realtime-2026-01-15',
    'qwen3-tts-vc-realtime': 'dashscope:qwen3-tts-vc-realtime-2026-01-15',
    'qwen3-tts-vc-realtime-2026-01-15': 'dashscope:qwen3-tts-vc-realtime-2026-01-15',
    'qwen3-tts-vc-2026-01-22': 'dashscope:qwen3-tts-vc-realtime-2026-01-15',
    'qwen3-tts': 'dashscope:qwen3-tts-vc-realtime-2026-01-15',
    'qwen-tts-vc': 'dashscope:qwen3-tts-vc-realtime-2026-01-15',
    'qwen-tts-vc-realtime': 'dashscope:qwen3-tts-vc-realtime-2026-01-15',
    'qwen-vc': 'dashscope:qwen3-tts-vc-realtime-2026-01-15',
    'dashscope:qwen3-tts-vc': 'dashscope:qwen3-tts-vc-realtime-2026-01-15',
    'dashscope:qwen3-tts-vc-realtime': 'dashscope:qwen3-tts-vc-realtime-2026-01-15',
    'dashscope:qwen3-tts-vc-2026-01-22': 'dashscope:qwen3-tts-vc-realtime-2026-01-15',
    'bailian:qwen3-tts-vc': 'dashscope:qwen3-tts-vc-realtime-2026-01-15',
    'bailian:qwen3-tts-vc-realtime': 'dashscope:qwen3-tts-vc-realtime-2026-01-15',
    'bailian:qwen3-tts-vc-realtime-2026-01-15': 'dashscope:qwen3-tts-vc-realtime-2026-01-15',
    'bailian:qwen3-tts-vc-2026-01-22': 'dashscope:qwen3-tts-vc-realtime-2026-01-15',
    'cosyvoice-v3-plus': 'dashscope:cosyvoice-v3-plus',
    'cosyvoice-v3': 'dashscope:cosyvoice-v3-plus',
    'cosyvoice-plus': 'dashscope:cosyvoice-v3-plus',
    'cosyvoice3-plus': 'dashscope:cosyvoice-v3-plus',
    'bailian:cosyvoice-v3-plus': 'dashscope:cosyvoice-v3-plus',
    'cosyvoice-v3-flash': 'dashscope:cosyvoice-v3-flash',
    'cosyvoice-flash': 'dashscope:cosyvoice-v3-flash',
    'cosyvoice3-flash': 'dashscope:cosyvoice-v3-flash',
    'bailian:cosyvoice-v3-flash': 'dashscope:cosyvoice-v3-flash',
    'seed-icl-2.0': 'volcengine:seed-icl-2.0',
    'seed-icl-2-0': 'volcengine:seed-icl-2.0',
    'seed-icl': 'volcengine:seed-icl-2.0',
    'icl-2.0': 'volcengine:seed-icl-2.0',
    'icl-2-0': 'volcengine:seed-icl-2.0',
    'icl2.0': 'volcengine:seed-icl-2.0',
    icl2: 'volcengine:seed-icl-2.0',
    'volcengine:seed-icl-2-0': 'volcengine:seed-icl-2.0',
    'doubao-seed-icl-2.0': 'volcengine:seed-icl-2.0',
    'doubao-icl-2.0': 'volcengine:seed-icl-2.0',
    'speech-2.8-hd': 'minimax:speech-2.8-hd',
    'speech-2-8-hd': 'minimax:speech-2.8-hd',
    'speech2.8-hd': 'minimax:speech-2.8-hd',
    'speech-2.8': 'minimax:speech-2.8-hd',
    'minimax-speech-2.8-hd': 'minimax:speech-2.8-hd',
    'speech-2.8-turbo': 'minimax:speech-2.8-turbo',
    'speech-2-8-turbo': 'minimax:speech-2.8-turbo',
    'speech2.8-turbo': 'minimax:speech-2.8-turbo',
    'minimax-speech-2.8-turbo': 'minimax:speech-2.8-turbo',
    'music-3.0': 'minimax:music-3.0',
    'music-3-0': 'minimax:music-3.0',
    'music3.0': 'minimax:music-3.0',
    'music-3': 'minimax:music-3.0',
    'minimax-music-3.0': 'minimax:music-3.0',
    'minimax-music': 'minimax:music-3.0',
  },
  text: {
    flash: 'deepseek:deepseek-flash',
    'deepseek-flash': 'deepseek:deepseek-flash',
    pro: 'deepseek:deepseek-v4-pro',
    'v4-pro': 'deepseek:deepseek-v4-pro',
    'deepseek-v4-pro': 'deepseek:deepseek-v4-pro',
    lite: 'volcengine:doubao-seed-2-1-lite-260915',
    'seed-lite': 'volcengine:doubao-seed-2-1-lite-260915',
    'seed-pro': 'volcengine:doubao-seed-2-1-pro-260915',
    'doubao-seed-evolving': 'volcengine:doubao-seed-evolving',
    'seed-evolving': 'volcengine:doubao-seed-evolving',
    evolving: 'volcengine:doubao-seed-evolving',
    'ark:doubao-seed-evolving': 'volcengine:doubao-seed-evolving',
    'qwen3.8-omni-flash': 'dashscope:qwen3.8-omni-flash',
    'qwen-3.8-omni-flash': 'dashscope:qwen3.8-omni-flash',
    'qwen3-8-omni-flash': 'dashscope:qwen3.8-omni-flash',
    'qwen3.8-omni': 'dashscope:qwen3.8-omni-flash',
    'qwen-omni-flash': 'dashscope:qwen3.8-omni-flash',
    'qwen-omni': 'dashscope:qwen3.8-omni-flash',
    'bailian:qwen3.8-omni-flash': 'dashscope:qwen3.8-omni-flash',
    'minimax-m4': 'minimax:MiniMax-M4',
    'minimax:minimax-m4': 'minimax:MiniMax-M4',
    m4: 'minimax:MiniMax-M4',
  },
};

export function tryNormalizeNodeModel(
  modality: NodeModalityKey,
  rawModel: unknown,
): string | undefined {
  if (typeof rawModel !== 'string') return undefined;
  const trimmed = rawModel.trim();
  if (!trimmed) return undefined;
  const list = NODE_MODEL_LISTS[modality];
  if (!list || list.length === 0) return trimmed;

  const low = trimmed.toLowerCase();
  const compact = low.replace(/\s+/g, '').replace(/_/g, '-');
  const bare = compact.includes(':') ? compact.split(':').slice(1).join(':') : compact;

  for (const m of list) {
    const mLow = m.id.toLowerCase();
    const mBare = mLow.includes(':') ? mLow.split(':').slice(1).join(':') : mLow;
    const lblCompact = m.label.toLowerCase().replace(/\s+/g, '').replace(/_/g, '-');
    if (
      low === mLow ||
      compact === mLow ||
      bare === mBare ||
      compact === lblCompact ||
      bare === lblCompact
    ) {
      return m.id;
    }
  }

  const aliases = NODE_MODEL_SHORTHANDS[modality] ?? {};
  if (aliases[compact]) return aliases[compact];
  if (aliases[bare]) return aliases[bare];
  if (modality === 'image') {
    if (isQwenImage30ProModel(compact)) return 'dashscope:qwen-image-3.0-pro';
    if (isWan27ImageProModel(compact)) return 'dashscope:wan2.7-image-pro';
    if (isSeedream50ProModel(bare)) return 'volcengine:doubao-seedream-5-0-pro';
    if (isSeedream50FlashModel(bare)) return 'volcengine:doubao-seedream-5-0-flash';
  }
  if (modality === 'video') {
    if (isWan22S2vModel(compact)) return 'dashscope:wan2.2-s2v';
    if (isWan30VideoModel(compact)) {
      return compact.includes('prime')
        ? 'dashscope:wan3.0-video-prime'
        : 'dashscope:wan3.0-video';
    }
    if (isMiniMaxHailuo23FastModel(compact)) return 'minimax:MiniMax-Hailuo-2.3-Fast';
    if (isMiniMaxHailuo23Model(compact)) return 'minimax:MiniMax-Hailuo-2.3';
    if (isMiniMaxH3Model(compact)) return 'minimax:MiniMax-H3';
    if (isKling45VideoModel(compact)) return 'kling:kling-4.5-preview';
    if (isKlingOmniVideoModel(compact)) return 'kling:kling-v3-omni';
    if (isKlingVideoModel(compact)) return 'kling:kling-v3';
    if (isSeedance26Model(compact)) return 'volcengine:doubao-seedance-2-6-261215';
  }
  if (modality === 'audio') {
    if (isMiniMaxSpeechTurboModel(compact)) return 'minimax:speech-2.8-turbo';
    if (isMiniMaxSpeechHdModel(compact)) return 'minimax:speech-2.8-hd';
    if (isMiniMaxMusicModel(compact)) return 'minimax:music-3.0';
    if (isQwen3TtsVcModel(compact)) return 'dashscope:qwen3-tts-vc-realtime-2026-01-15';
    if (isCosyVoiceV3FlashModel(compact)) return 'dashscope:cosyvoice-v3-flash';
    if (isCosyVoiceV3PlusModel(compact)) return 'dashscope:cosyvoice-v3-plus';
    if (isVolcengineIcl20Model(compact)) return 'volcengine:seed-icl-2.0';
    if (isSeedAudio15Model(compact)) return 'volcengine:doubao-seed-audio-1-5-261128';
  }
  if (modality === 'text') {
    if (isDoubaoSeedEvolvingModel(compact)) return 'volcengine:doubao-seed-evolving';
    if (isQwen38OmniFlashModel(compact)) return 'dashscope:qwen3.8-omni-flash';
    if (isMiniMaxM4Model(compact)) return 'minimax:MiniMax-M4';
  }
  if (
    bare.startsWith('ep-') &&
    (modality === 'image' || modality === 'video' || modality === 'text' || modality === 'audio')
  ) {
    const epId = trimmed.includes(':') ? trimmed.split(':').slice(1).join(':').trim() : trimmed;
    return `volcengine:${epId}`;
  }
  return trimmed;
}

export function resolveCanonicalNodeModel(
  modality: NodeModalityKey,
  rawModel: unknown,
): string {
  const list = NODE_MODEL_LISTS[modality];
  const fallback = list[0].id;
  const norm = tryNormalizeNodeModel(modality, rawModel);
  if (norm && (list.some((m) => m.id === norm) || /^volcengine:ep-/i.test(norm))) {
    return norm;
  }
  return fallback;
}

export const normalizeNodeModelId = resolveCanonicalNodeModel;
