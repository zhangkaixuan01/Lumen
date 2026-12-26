import type { MediaQualityTier } from '../agentPreferences';
import {
  isCosyVoiceAudioModel,
  isCosyVoiceV3FlashModel,
  isCosyVoiceV3PlusModel,
  isDashScopeImageModel,
  isDoubaoSeedEvolvingModel,
  isHappyWanVideoModel,
  isKling45VideoModel,
  isKlingOmniVideoModel,
  isKlingVideoModel,
  isMiniMaxH3Model,
  isMiniMaxHailuo23FastModel,
  isMiniMaxHailuo23Model,
  isMiniMaxM4Model,
  isMiniMaxMusicModel,
  isMiniMaxSpeechHdModel,
  isMiniMaxSpeechModel,
  isMiniMaxSpeechTurboModel,
  isMiniMaxVideoModel,
  isQwen38OmniFlashModel,
  isQwen3TtsVcModel,
  isQwenImage30ProModel,
  isSeedAudio15Model,
  isSeedance26Model,
  isVolcengineIcl20Model,
  isWan22S2vModel,
  isWan27ImageProModel,
  isWan30VideoModel,
} from './names';
import { NODE_MODEL_LISTS, resolveCanonicalNodeModel, type NodeModalityKey } from './normalization';

export const ECONOMY_NODE_MODEL_BY_MODALITY: Record<'image' | 'video', string> = {
  image: 'volcengine:doubao-seedream-5-0-flash',
  video: 'volcengine:doubao-seedance-2-5-flash',
};

export const QUALITY_NODE_MODEL_BY_MODALITY: Record<'image' | 'video', string> = {
  image: 'volcengine:doubao-seedream-5-5-261028',
  video: 'volcengine:doubao-seedance-2-6-261215',
};

export function resolveDefaultModelForTier(
  modality: NodeModalityKey,
  tier: MediaQualityTier,
): string | undefined {
  if (modality !== 'image' && modality !== 'video') return undefined;
  if (tier === 'economy') return ECONOMY_NODE_MODEL_BY_MODALITY[modality];
  if (tier === 'quality') return QUALITY_NODE_MODEL_BY_MODALITY[modality];
  return undefined;
}

export function resolveTierTargetModel(
  modality: NodeModalityKey,
  currentModel: unknown,
  toTier: 'economy' | 'quality',
): string {
  const canonical = resolveCanonicalNodeModel(modality, currentModel);
  if (modality === 'image') {
    if (isDashScopeImageModel(canonical)) {
      return canonical;
    }
    return toTier === 'economy'
      ? ECONOMY_NODE_MODEL_BY_MODALITY.image
      : QUALITY_NODE_MODEL_BY_MODALITY.image;
  }
  if (modality === 'video') {
    if (isWan22S2vModel(canonical)) {
      return 'dashscope:wan2.2-s2v';
    }
    if (isWan30VideoModel(canonical)) {
      return toTier === 'economy' ? 'dashscope:wan3.0-video' : 'dashscope:wan3.0-video-prime';
    }
    if (isHappyWanVideoModel(canonical)) {
      return toTier === 'economy' ? 'dashscope:happywan' : 'dashscope:happywan-prime';
    }
    if (isMiniMaxVideoModel(canonical)) {
      if (toTier === 'economy') {
        return 'minimax:MiniMax-Hailuo-2.3-Fast';
      }
      return isMiniMaxH3Model(canonical) ? 'minimax:MiniMax-H3' : 'minimax:MiniMax-Hailuo-2.3';
    }
    if (isKlingVideoModel(canonical)) {
      return canonical;
    }
    return toTier === 'economy'
      ? ECONOMY_NODE_MODEL_BY_MODALITY.video
      : QUALITY_NODE_MODEL_BY_MODALITY.video;
  }
  if (modality === 'audio') {
    if (isMiniMaxSpeechModel(canonical)) {
      return toTier === 'economy' ? 'minimax:speech-2.8-turbo' : 'minimax:speech-2.8-hd';
    }
    if (isMiniMaxMusicModel(canonical)) {
      return 'minimax:music-3.0';
    }
    if (isCosyVoiceAudioModel(canonical)) {
      return toTier === 'economy' ? 'dashscope:cosyvoice-v3-flash' : 'dashscope:cosyvoice-v3-plus';
    }
    if (isQwen3TtsVcModel(canonical) || isVolcengineIcl20Model(canonical)) {
      return canonical;
    }
    return toTier === 'economy'
      ? 'volcengine:seed-audio-1.0'
      : 'volcengine:doubao-seed-audio-1-5-261128';
  }
  if (canonical.startsWith('deepseek:')) {
    return toTier === 'economy' ? 'deepseek:deepseek-flash' : 'deepseek:deepseek-v4-pro';
  }
  return canonical;
}

export function isFlashNodeModel(
  modality: NodeModalityKey,
  rawModel?: unknown,
): boolean {
  const canonical = resolveCanonicalNodeModel(modality, rawModel);
  const low = canonical.toLowerCase();
  return (
    low.includes('flash') ||
    low.includes('-fast') ||
    low.includes('-turbo') ||
    low.includes('-lite') ||
    canonical === 'dashscope:happywan' ||
    canonical === 'dashscope:wan3.0-video'
  );
}

export function getShortNodeModelLabel(
  modality: NodeModalityKey,
  rawModel?: unknown,
): string {
  const canonical = resolveCanonicalNodeModel(modality, rawModel);
  if (modality === 'image') {
    if (isQwenImage30ProModel(canonical)) return 'Qwen-Image 3.0 Pro';
    if (isWan27ImageProModel(canonical)) return 'Wan 2.7 Image Pro';
    if (canonical.includes('5-0-flash')) return '5.0 Flash';
    if (canonical.includes('5-0-pro')) return '5.0 Pro';
    if (canonical.includes('5-5')) return 'Seedream 5.5';
    const foundImg = NODE_MODEL_LISTS.image.find((m) => m.id === canonical);
    return foundImg?.label ?? canonical;
  }
  if (modality === 'video') {
    if (isWan22S2vModel(canonical)) return 'Wan 2.2 S2V';
    if (isWan30VideoModel(canonical)) {
      return canonical.includes('prime') ? 'Wan 3.0 Prime' : 'Wan 3.0';
    }
    if (canonical.includes('happywan-prime')) return 'HappyWan Prime';
    if (canonical.includes('happywan')) return 'HappyWan';
    if (isMiniMaxH3Model(canonical)) return 'MiniMax H3';
    if (isMiniMaxHailuo23FastModel(canonical)) return 'Hailuo 2.3 Fast';
    if (isMiniMaxHailuo23Model(canonical)) return 'Hailuo 2.3';
    if (isKling45VideoModel(canonical)) return 'Kling 4.5';
    if (isKlingOmniVideoModel(canonical)) return 'Kling 3.0 Omni';
    if (isKlingVideoModel(canonical)) return 'Kling 3.0';
    if (isSeedance26Model(canonical)) return 'Seedance 2.6';
    if (canonical.includes('2-5-flash')) return '2.5 Flash';
    if (canonical.includes('2-0')) return 'Seedance 2.0';
    if (canonical.includes('2-5')) return 'Seedance 2.5';
    const foundVid = NODE_MODEL_LISTS.video.find((m) => m.id === canonical);
    return foundVid?.label ?? canonical;
  }
  if (modality === 'audio') {
    if (isMiniMaxSpeechHdModel(canonical)) return 'Speech 2.8 HD';
    if (isMiniMaxSpeechTurboModel(canonical)) return 'Speech 2.8 Turbo';
    if (isMiniMaxMusicModel(canonical)) return 'MiniMax Music 3.0';
    if (isQwen3TtsVcModel(canonical)) return 'Qwen3-TTS 复刻';
    if (isCosyVoiceV3PlusModel(canonical)) return 'CosyVoice v3 Plus';
    if (isCosyVoiceV3FlashModel(canonical)) return 'CosyVoice v3 Flash';
    if (isVolcengineIcl20Model(canonical)) return '豆包复刻 2.0';
    if (isSeedAudio15Model(canonical)) return 'Seed Audio 1.5';
    if (canonical === 'volcengine:seed-audio-1.0') return 'Seed Audio 1.0';
    const foundAud = NODE_MODEL_LISTS.audio.find((m) => m.id === canonical);
    return foundAud?.label ?? canonical;
  }
  if (isDoubaoSeedEvolvingModel(canonical)) return 'Seed Evolving';
  if (isQwen38OmniFlashModel(canonical)) return 'Qwen 3.8 Omni';
  if (isMiniMaxM4Model(canonical)) return 'MiniMax M4';
  const found = NODE_MODEL_LISTS[modality].find((m) => m.id === canonical);
  return found?.label ?? canonical;
}

export interface NodeProviderStatusLike {
  loaded?: boolean;
  deepseekEnabled?: boolean;
  arkEnabled?: boolean;
  speechEnabled?: boolean;
  dashscopeEnabled?: boolean;
  dashscopeAudioEnabled?: boolean;
  dashscopeKeyEnabled?: boolean;
  dashscopeWorkspaceEnabled?: boolean;
  volcengineIclEnabled?: boolean;
  minimaxEnabled?: boolean;
  klingEnabled?: boolean;
}

export type ProviderStatusLike = NodeProviderStatusLike;

export function isNodeModelProviderConfigured(
  modality: 'image' | 'video' | 'audio' | 'text',
  rawModel: unknown,
  status: NodeProviderStatusLike,
): boolean {
  const canonical = resolveCanonicalNodeModel(modality, rawModel);
  const hasDashscopeKey = Boolean(
    status.dashscopeKeyEnabled ?? status.dashscopeAudioEnabled ?? status.dashscopeEnabled,
  );
  const hasDashscopeWorkspace = Boolean(
    status.dashscopeWorkspaceEnabled ?? status.dashscopeEnabled,
  );

  if (modality === 'image') {
    if (isDashScopeImageModel(canonical)) {
      return hasDashscopeKey;
    }
    return Boolean(status.arkEnabled);
  }

  if (modality === 'video') {
    if (isWan22S2vModel(canonical) || isWan30VideoModel(canonical)) {
      return hasDashscopeKey;
    }
    if (isHappyWanVideoModel(canonical)) {
      return hasDashscopeWorkspace;
    }
    if (isMiniMaxVideoModel(canonical)) {
      return Boolean(status.minimaxEnabled);
    }
    if (isKlingVideoModel(canonical)) {
      return Boolean(status.klingEnabled);
    }
    return Boolean(status.arkEnabled);
  }

  if (modality === 'audio') {
    if (isMiniMaxSpeechModel(canonical) || isMiniMaxMusicModel(canonical)) {
      return Boolean(status.minimaxEnabled);
    }
    if (isQwen3TtsVcModel(canonical) || isCosyVoiceAudioModel(canonical)) {
      return hasDashscopeKey;
    }
    if (isVolcengineIcl20Model(canonical)) {
      return Boolean(status.volcengineIclEnabled ?? status.speechEnabled);
    }
    if (isSeedAudio15Model(canonical)) {
      return Boolean(status.arkEnabled);
    }
    return Boolean(status.speechEnabled);
  }

  // modality === 'text'
  if (canonical.startsWith('deepseek:')) {
    return Boolean(status.deepseekEnabled);
  }
  if (isQwen38OmniFlashModel(canonical) || canonical.startsWith('dashscope:')) {
    return hasDashscopeKey;
  }
  if (isMiniMaxM4Model(canonical) || canonical.startsWith('minimax:')) {
    return Boolean(status.minimaxEnabled);
  }
  return Boolean(status.arkEnabled);
}

export function getMissingProviderHintForNodeModel(
  modality: 'image' | 'video' | 'audio' | 'text',
  rawModel: unknown,
): string {
  const canonical = resolveCanonicalNodeModel(modality, rawModel);
  if (modality === 'image') {
    if (isDashScopeImageModel(canonical)) {
      return '未配置阿里云百炼 API Key';
    }
    return '未配置火山方舟 Ark API Key';
  }
  if (modality === 'video') {
    if (isWan22S2vModel(canonical) || isWan30VideoModel(canonical)) {
      return '未配置阿里云百炼 API Key';
    }
    if (isHappyWanVideoModel(canonical)) {
      return '未配置阿里云百炼 API Key 与专属空间域名';
    }
    if (isMiniMaxVideoModel(canonical)) {
      return '未配置 MiniMax API Key';
    }
    if (isKlingVideoModel(canonical)) {
      return '未配置可灵 Kling API Key（或 AK/SK）';
    }
    return '未配置火山方舟 Ark API Key';
  }
  if (modality === 'audio') {
    if (isMiniMaxSpeechModel(canonical) || isMiniMaxMusicModel(canonical)) {
      return '未配置 MiniMax API Key';
    }
    if (isQwen3TtsVcModel(canonical) || isCosyVoiceAudioModel(canonical)) {
      return '未配置阿里云百炼 API Key';
    }
    if (isVolcengineIcl20Model(canonical)) {
      return '未配置火山语音 Key / S_ 复刻槽位';
    }
    if (isSeedAudio15Model(canonical)) {
      return '未配置火山方舟 Ark API Key';
    }
    return '未配置火山豆包语音 Key';
  }
  if (canonical.startsWith('deepseek:')) {
    return '未配置 DeepSeek API Key';
  }
  if (isQwen38OmniFlashModel(canonical) || canonical.startsWith('dashscope:')) {
    return '未配置阿里云百炼 API Key';
  }
  if (isMiniMaxM4Model(canonical) || canonical.startsWith('minimax:')) {
    return '未配置 MiniMax API Key';
  }
  return '未配置火山方舟 Ark API Key';
}

export function resolveSmartDefaultNodeModel(
  modality: NodeModalityKey,
  providerStatus?: NodeProviderStatusLike | null,
  mediaQualityTier?: MediaQualityTier,
): string {
  const tier: MediaQualityTier =
    mediaQualityTier === 'economy' || mediaQualityTier === 'quality' ? mediaQualityTier : 'auto';
  const status = providerStatus ?? null;
  const isStatusLoaded =
    Boolean(status) && (!('loaded' in (status ?? {})) || status?.loaded !== false);

  if (!isStatusLoaded || !status) {
    if (modality === 'image' || modality === 'video') {
      return resolveDefaultModelForTier(modality, tier) ?? NODE_MODEL_LISTS[modality][0].id;
    }
    if (modality === 'audio') {
      return tier === 'quality'
        ? 'volcengine:doubao-seed-audio-1-5-261128'
        : 'volcengine:seed-audio-1.0';
    }
    return tier === 'quality' ? 'deepseek:deepseek-v4-pro' : 'deepseek:deepseek-flash';
  }

  const hasDashscopeKey = Boolean(
    status.dashscopeKeyEnabled ?? status.dashscopeAudioEnabled ?? status.dashscopeEnabled,
  );
  const hasDashscopeWorkspace = Boolean(
    status.dashscopeWorkspaceEnabled ?? status.dashscopeEnabled,
  );

  if (modality === 'image') {
    if (status.arkEnabled) {
      return tier === 'economy'
        ? ECONOMY_NODE_MODEL_BY_MODALITY.image
        : QUALITY_NODE_MODEL_BY_MODALITY.image;
    }
    if (hasDashscopeKey) {
      return tier === 'economy' ? 'dashscope:qwen-image-3.0-pro' : 'dashscope:wan2.7-image-pro';
    }
    return resolveDefaultModelForTier('image', tier) ?? NODE_MODEL_LISTS.image[0].id;
  }

  if (modality === 'video') {
    // Never pick special-input-only `dashscope:wan2.2-s2v` or `minimax:MiniMax-Hailuo-2.3-Fast` for blank nodes
    if (status.arkEnabled) {
      if (tier === 'economy') return ECONOMY_NODE_MODEL_BY_MODALITY.video;
      if (tier === 'quality') return QUALITY_NODE_MODEL_BY_MODALITY.video;
      return 'volcengine:doubao-seedance-2-5-260628';
    }
    if (hasDashscopeKey || hasDashscopeWorkspace) {
      if (tier === 'quality') {
        return hasDashscopeWorkspace
          ? 'dashscope:happywan-prime'
          : 'dashscope:wan3.0-video-prime';
      }
      return 'dashscope:wan3.0-video';
    }
    if (status.klingEnabled) {
      return tier === 'quality' ? 'kling:kling-v3-omni' : 'kling:kling-v3';
    }
    if (status.minimaxEnabled) {
      return tier === 'economy' ? 'minimax:MiniMax-Hailuo-2.3' : 'minimax:MiniMax-H3';
    }
    return resolveDefaultModelForTier('video', tier) ?? NODE_MODEL_LISTS.video[0].id;
  }

  if (modality === 'audio') {
    // Never pick legacy-account-only `minimax:music-3.0` for blank nodes
    if (status.speechEnabled && status.arkEnabled) {
      return tier === 'quality'
        ? 'volcengine:doubao-seed-audio-1-5-261128'
        : 'volcengine:seed-audio-1.0';
    }
    if (status.speechEnabled) {
      return 'volcengine:seed-audio-1.0';
    }
    if (status.arkEnabled) {
      return 'volcengine:doubao-seed-audio-1-5-261128';
    }
    if (status.minimaxEnabled) {
      return tier === 'economy' ? 'minimax:speech-2.8-turbo' : 'minimax:speech-2.8-hd';
    }
    if (hasDashscopeKey) {
      return tier === 'quality' ? 'dashscope:cosyvoice-v3-plus' : 'dashscope:cosyvoice-v3-flash';
    }
    if (status.volcengineIclEnabled) {
      return 'volcengine:seed-icl-2.0';
    }
    return 'volcengine:seed-audio-1.0';
  }

  // modality === 'text'
  if (status.deepseekEnabled) {
    return tier === 'quality' ? 'deepseek:deepseek-v4-pro' : 'deepseek:deepseek-flash';
  }
  if (status.arkEnabled) {
    return tier === 'economy'
      ? 'volcengine:doubao-seed-2-1-lite-260915'
      : 'volcengine:doubao-seed-2-1-pro-260915';
  }
  if (hasDashscopeKey) {
    return 'dashscope:qwen3.8-omni-flash';
  }
  if (status.minimaxEnabled) {
    return 'minimax:MiniMax-M4';
  }
  return tier === 'quality' ? 'deepseek:deepseek-v4-pro' : 'deepseek:deepseek-flash';
}

export function getNextCycledNodeModel(
  modality: NodeModalityKey,
  rawModel?: unknown,
  providerStatus?: NodeProviderStatusLike | null,
): string {
  const list = NODE_MODEL_LISTS[modality];
  if (!list || list.length === 0) return '';
  if (list.length === 1) return list[0].id;
  const canonical = resolveCanonicalNodeModel(modality, rawModel);
  const shouldFilter =
    Boolean(providerStatus) &&
    (!('loaded' in (providerStatus ?? {})) || providerStatus?.loaded !== false);
  if (shouldFilter && providerStatus) {
    const configuredList = list.filter((m) =>
      isNodeModelProviderConfigured(modality, m.id, providerStatus),
    );
    if (configuredList.length > 0) {
      const startIdx = list.findIndex((m) => m.id === canonical);
      if (startIdx >= 0) {
        for (let offset = 1; offset <= list.length; offset += 1) {
          const cand = list[(startIdx + offset) % list.length];
          if (isNodeModelProviderConfigured(modality, cand.id, providerStatus)) {
            return cand.id;
          }
        }
      }
      return configuredList[0].id;
    }
  }
  const idx = list.findIndex((m) => m.id === canonical);
  const nextIdx = idx >= 0 ? (idx + 1) % list.length : 0;
  return list[nextIdx].id;
}
