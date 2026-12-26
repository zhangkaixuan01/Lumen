export type ImageRatio =
  | '1:1'
  | '4:3'
  | '3:4'
  | '16:9'
  | '9:16'
  | '3:2'
  | '2:3'
  | '4:5'
  | '21:9';

export type ImageResolution = '1K' | '1.5K' | '2K' | '4K';

export const IMAGE_RESOLUTIONS: readonly ImageResolution[] = ['1K', '1.5K', '2K', '4K'] as const;

export interface ImageModelMeta {
  id: string;
  label: string;
  tags: string[];
  accent: 'pro' | 'studio' | 'fast';
}

export const IMAGE_MODELS: ImageModelMeta[] = [
  {
    id: 'volcengine:doubao-seedream-5-5-261028',
    label: 'Seedream 5.5',
    tags: ['多图参考', '4K / 拆层', '5 ~ 15s'],
    accent: 'pro',
  },
  {
    id: 'volcengine:doubao-seedream-5-0-pro',
    label: 'Seedream 5.0 Pro',
    tags: ['电影质感', '最高 2K', '5 ~ 12s'],
    accent: 'studio',
  },
  {
    id: 'volcengine:doubao-seedream-5-0-flash',
    label: 'Seedream 5.0 Flash',
    tags: ['快速出图', '最高 2K · 低成本', '3 ~ 6s'],
    accent: 'fast',
  },
  {
    id: 'dashscope:qwen-image-3.0-pro',
    label: 'Qwen-Image 3.0 Pro',
    tags: ['中英文字排版', '4.5K 长提示词 · 2K', '百炼'],
    accent: 'studio',
  },
  {
    id: 'dashscope:wan2.7-image-pro',
    label: 'Wan 2.7 Image Pro',
    tags: ['写实摄影 / 多图', '最高 4K · 组图', '百炼'],
    accent: 'pro',
  },
];

export type VideoRatio = '16:9' | '4:3' | '1:1' | '3:4' | '9:16' | '21:9' | 'adaptive';
export type VideoResolution = '480p' | '720p' | '768p' | '1080p' | '2k' | '4k';
export type VideoMode = 'first_last' | 'reference' | 'edit' | 'extend';

export const VIDEO_RESOLUTIONS: readonly VideoResolution[] = [
  '480p',
  '720p',
  '768p',
  '1080p',
  '2k',
  '4k',
] as const;
export const VIDEO_DURATIONS = [4, 5, 6, 7, 8, 9, 10, 11, 12] as const;
export const SEEDANCE_25_VIDEO_DURATIONS = [4, 5, 8, 10, 12, 15, 20, 30] as const;
export const SEEDANCE_20_VIDEO_DURATIONS = [4, 5, 6, 8, 10, 12, 15] as const;
export const HAPPYWAN_VIDEO_DURATIONS = [2, 5, 8, 10, 15, 20, 30, 45] as const;
export const WAN30_VIDEO_DURATIONS = [2, 5, 8, 10, 15, 20, 30] as const;
export const HAILUO_23_VIDEO_DURATIONS = [6, 10] as const;
export const KLING_V3_VIDEO_DURATIONS = [3, 5, 8, 10, 12, 15] as const;
export const KLING_45_VIDEO_DURATIONS = [3, 5, 10, 15, 20, 30, 45] as const;

export interface VideoModelMeta {
  id: string;
  label: string;
  tags: string[];
  accent: 'pro' | 'flash' | 'classic' | 'happywan' | 'prime';
}

export const VIDEO_MODELS: VideoModelMeta[] = [
  {
    id: 'volcengine:doubao-seedance-2-5-260628',
    label: 'Seedance 2.5',
    tags: ['全能参考 30图/10视/10音', '4~30s · 4K', '样片升清'],
    accent: 'pro',
  },
  {
    id: 'volcengine:doubao-seedance-2-6-261215',
    label: 'Seedance 2.6',
    tags: ['新一代旗舰 30图/10视/10音', '4~30s · 720p~4K', '编辑/延长'],
    accent: 'pro',
  },
  {
    id: 'volcengine:doubao-seedance-2-5-flash',
    label: 'Seedance 2.5 Flash',
    tags: ['快速低成本', '4~30s · 480p/720p', '10图/5视/5音'],
    accent: 'flash',
  },
  {
    id: 'volcengine:doubao-seedance-2-0',
    label: 'Seedance 2.0',
    tags: ['全模态参考 9图/3视/3音', '4~15s · 4K', '编辑/延长'],
    accent: 'classic',
  },
  {
    id: 'dashscope:wan3.0-video',
    label: '万相 Wan 3.0',
    tags: ['阿里百炼', '2~30s · 10图/5视/5音', '全模态参考'],
    accent: 'happywan',
  },
  {
    id: 'dashscope:wan3.0-video-prime',
    label: '万相 Wan 3.0 Prime',
    tags: ['阿里百炼 · 优速版', '2~30s · 10图/5视/5音', '全模态参考'],
    accent: 'prime',
  },
  {
    id: 'dashscope:wan2.2-s2v',
    label: '万相 Wan 2.2 数字人口型',
    tags: ['人像口型专精', '1图+1音 ≤20s', '480p/720p'],
    accent: 'happywan',
  },
  {
    id: 'dashscope:happywan',
    label: 'HappyWan',
    tags: ['阿里百炼', '最长 45s', '全能参考'],
    accent: 'happywan',
  },
  {
    id: 'dashscope:happywan-prime',
    label: 'HappyWan Prime',
    tags: ['阿里百炼', '优速版', '最长 45s'],
    accent: 'prime',
  },
  {
    id: 'minimax:MiniMax-H3',
    label: '海螺 MiniMax H3',
    tags: ['多模态参考', '4~15s · 最高 2K', '原生音画'],
    accent: 'pro',
  },
  {
    id: 'minimax:MiniMax-Hailuo-2.3',
    label: '海螺 Hailuo 2.3',
    tags: ['细腻微表情', '6s/10s · 768p/1080p', 'MiniMax'],
    accent: 'classic',
  },
  {
    id: 'minimax:MiniMax-Hailuo-2.3-Fast',
    label: '海螺 Hailuo 2.3 Fast',
    tags: ['极速高性价比', '6s/10s · 快速试镜', 'MiniMax'],
    accent: 'flash',
  },
  {
    id: 'kling:kling-v3',
    label: '可灵 Kling 3.0',
    tags: ['高动态肢体动作', '3~15s · 720p/1080p', '原生音效'],
    accent: 'pro',
  },
  {
    id: 'kling:kling-v3-omni',
    label: '可灵 Kling 3.0 Omni',
    tags: ['多主体/视频参考', '3~15s · Omni', '可灵'],
    accent: 'classic',
  },
  {
    id: 'kling:kling-4.5-preview',
    label: '可灵 Kling 4.5 Preview',
    tags: ['最长 45s 长叙事', '480p样片 / 1080p正片', '16K长脚本'],
    accent: 'prime',
  },
];

export type AudioPurpose = 'music' | 'voice' | 'sfx' | 'separate' | 'dubbing';
export type AudioFormat = 'wav' | 'mp3' | 'ogg_opus';
export type AudioDialogueEnhancement = 'off' | 'low' | 'medium' | 'high';
export type AudioProviderKind = 'volcengine' | 'dashscope' | 'minimax';

export interface AudioModelMeta {
  id: string;
  label: string;
  tags: string[];
  provider?: AudioProviderKind;
  isVoiceClone?: boolean;
  recommended?: boolean;
}

export const AUDIO_MODELS: AudioModelMeta[] = [
  {
    id: 'volcengine:seed-audio-1.0',
    label: 'Seed Audio 1.0',
    tags: ['含人声歌曲/配乐/音效', '豆包语音', '最长 2min'],
    provider: 'volcengine',
    isVoiceClone: false,
  },
  {
    id: 'volcengine:doubao-seed-audio-1-5-261128',
    label: 'Seed Audio 1.5',
    tags: ['配音/纯配乐/音效', '最长 6min', '分轨/视频翻配'],
    provider: 'volcengine',
    isVoiceClone: false,
  },
  {
    id: 'dashscope:cosyvoice-v3-flash',
    label: 'CosyVoice v3 Flash',
    tags: ['百炼高保真复刻 · 首选', '极速低价', '3~20s参考'],
    provider: 'dashscope',
    isVoiceClone: true,
    recommended: true,
  },
  {
    id: 'dashscope:cosyvoice-v3-plus',
    label: 'CosyVoice v3 Plus',
    tags: ['百炼专业声音复刻', '细腻情感', '3~20s参考'],
    provider: 'dashscope',
    isVoiceClone: true,
  },
  {
    id: 'dashscope:qwen3-tts-vc-realtime-2026-01-15',
    label: 'Qwen3-TTS 声音复刻',
    tags: ['百炼实时复刻', '多语种', '3~20s参考'],
    provider: 'dashscope',
    isVoiceClone: true,
  },
  {
    id: 'volcengine:seed-icl-2.0',
    label: '豆包声音复刻 2.0 (ICL)',
    tags: ['火山语音', 'S_... 专属槽位', '10次训练额度'],
    provider: 'volcengine',
    isVoiceClone: true,
  },
  {
    id: 'minimax:speech-2.8-hd',
    label: 'MiniMax Speech 2.8 HD',
    tags: ['广播剧级情绪配音', '语气词 / 停顿标签', 'MiniMax'],
    provider: 'minimax',
    isVoiceClone: false,
  },
  {
    id: 'minimax:speech-2.8-turbo',
    label: 'MiniMax Speech 2.8 Turbo',
    tags: ['极速情绪配音', '高性价比', 'MiniMax'],
    provider: 'minimax',
    isVoiceClone: false,
  },
  {
    id: 'minimax:music-3.0',
    label: 'MiniMax Music 3.0',
    tags: ['完整歌曲 / 纯配乐', '支持结构化歌词', '仅限存量老号'],
    provider: 'minimax',
    isVoiceClone: false,
  },
];

export type ThinkingEffort = 'off' | 'fast' | 'expert';

export interface LlmModelMeta {
  id: string;
  label: string;
  tags: string[];
  accent: 'spark' | 'zap' | 'deep';
}

export const TEXT_MODELS: LlmModelMeta[] = [
  {
    id: 'deepseek:deepseek-flash',
    label: 'DeepSeek V4 Flash',
    tags: ['高速敏捷', '高性价比', '2 ~ 6s'],
    accent: 'zap',
  },
  {
    id: 'deepseek:deepseek-v4-pro',
    label: 'DeepSeek V4 Pro',
    tags: ['旗舰推理', '深度创作', '6 ~ 18s'],
    accent: 'deep',
  },
  {
    id: 'volcengine:doubao-seed-2-1-pro-260915',
    label: 'Doubao Seed 2.1 Pro',
    tags: ['多模态理解', '高质量', '5 ~ 15s'],
    accent: 'spark',
  },
  {
    id: 'volcengine:doubao-seed-2-1-lite-260915',
    label: 'Doubao Seed 2.1 Lite',
    tags: ['轻量快速', '低成本', '3 ~ 8s'],
    accent: 'zap',
  },
  {
    id: 'volcengine:deepseek-v3-1',
    label: 'DeepSeek V3.1',
    tags: ['深度推理', '高质量', '10 ~ 20s'],
    accent: 'deep',
  },
  {
    id: 'volcengine:doubao-seed-evolving',
    label: 'Doubao Seed Evolving',
    tags: ['1M 全模态推理', '图/视/音理解', '火山方舟'],
    accent: 'spark',
  },
  {
    id: 'dashscope:qwen3.8-omni-flash',
    label: 'Qwen 3.8 Omni Flash',
    tags: ['原生图/视/音理解', '高速低成本', '阿里百炼'],
    accent: 'zap',
  },
  {
    id: 'minimax:MiniMax-M4',
    label: 'MiniMax M4',
    tags: ['2.74T MoE 推理', '1M 超长上下文', 'MiniMax'],
    accent: 'deep',
  },
];

export const TEXT_LLM_MODELS = TEXT_MODELS;
