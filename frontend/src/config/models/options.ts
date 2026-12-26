import {
  type AudioDialogueEnhancement,
  type AudioFormat,
  type AudioPurpose,
  type ThinkingEffort,
} from './catalog';

export const AUDIO_DUBBING_LANGUAGES: readonly { code: string; label: string }[] = [
  { code: 'en', label: '英语 (en)' },
  { code: 'zh', label: '中文 (zh)' },
  { code: 'ja', label: '日语 (ja)' },
  { code: 'ko', label: '韩语 (ko)' },
  { code: 'fr', label: '法语 (fr)' },
  { code: 'de', label: '德语 (de)' },
  { code: 'es-ES', label: '西班牙语-西班牙 (es-ES)' },
  { code: 'es-MX', label: '西班牙语-墨西哥 (es-MX)' },
  { code: 'pt-BR', label: '葡萄牙语-巴西 (pt-BR)' },
  { code: 'pt-PT', label: '葡萄牙语-葡萄牙 (pt-PT)' },
  { code: 'ru', label: '俄语 (ru)' },
  { code: 'it', label: '意大利语 (it)' },
  { code: 'ar', label: '阿拉伯语 (ar)' },
  { code: 'th', label: '泰语 (th)' },
  { code: 'vi', label: '越南语 (vi)' },
  { code: 'id', label: '印尼语 (id)' },
  { code: 'ms', label: '马来语 (ms)' },
  { code: 'fil', label: '菲律宾语 (fil)' },
  { code: 'hi', label: '印地语 (hi)' },
  { code: 'tr', label: '土耳其语 (tr)' },
  { code: 'nl', label: '荷兰语 (nl)' },
  { code: 'pl', label: '波兰语 (pl)' },
  { code: 'sv', label: '瑞典语 (sv)' },
  { code: 'fi', label: '芬兰语 (fi)' },
  { code: 'da', label: '丹麦语 (da)' },
  { code: 'no', label: '挪威语 (no)' },
  { code: 'cs', label: '捷克语 (cs)' },
  { code: 'hu', label: '匈牙利语 (hu)' },
  { code: 'el', label: '希腊语 (el)' },
  { code: 'ro', label: '罗马尼亚语 (ro)' },
] as const;

export const AUDIO_DIALOGUE_ENHANCEMENT_OPTIONS: readonly {
  value: AudioDialogueEnhancement;
  label: string;
}[] = [
  { value: 'off', label: '关闭' },
  { value: 'low', label: '轻度' },
  { value: 'medium', label: '中度' },
  { value: 'high', label: '强力' },
] as const;

export const AUDIO_PURPOSES: {
  id: AudioPurpose;
  label: string;
  desc: string;
  onlySeedAudio15?: boolean;
}[] = [
  { id: 'music', label: '音乐', desc: '背景配乐、氛围旋律与歌曲' },
  { id: 'voice', label: '语音', desc: '旁白解说、角色配音与对白' },
  { id: 'sfx', label: '音效', desc: '环境氛围音、动作与转场拟音' },
  {
    id: 'separate',
    label: '音频分轨',
    desc: '1.5 专属 · 拆分为人声/BGM/音效多轨',
    onlySeedAudio15: true,
  },
  {
    id: 'dubbing',
    label: '视频翻配',
    desc: '1.5 专属 · 30 语种克隆原声翻配视频',
    onlySeedAudio15: true,
  },
];

export const AUDIO_FORMAT_OPTIONS: { id: AudioFormat; label: string }[] = [
  { id: 'wav', label: 'WAV' },
  { id: 'mp3', label: 'MP3' },
  { id: 'ogg_opus', label: 'OGG' },
];

export type MinimaxSpeechEmotion =
  | 'auto'
  | 'calm'
  | 'happy'
  | 'sad'
  | 'angry'
  | 'surprised'
  | 'fearful'
  | 'disgusted'
  | 'fluent';

export const MINIMAX_SPEECH_EMOTIONS: readonly {
  id: MinimaxSpeechEmotion;
  value: MinimaxSpeechEmotion;
  label: string;
}[] = [
  { id: 'auto', value: 'auto', label: '自动情绪' },
  { id: 'calm', value: 'calm', label: '平静舒缓' },
  { id: 'happy', value: 'happy', label: '开心愉悦' },
  { id: 'sad', value: 'sad', label: '悲伤低落' },
  { id: 'angry', value: 'angry', label: '愤怒激动' },
  { id: 'surprised', value: 'surprised', label: '惊讶意外' },
  { id: 'fearful', value: 'fearful', label: '恐惧紧张' },
  { id: 'disgusted', value: 'disgusted', label: '嫌弃厌恶' },
  { id: 'fluent', value: 'fluent', label: '流畅播报' },
] as const;

export const TEXT_THINKING_OPTIONS: { id: ThinkingEffort; label: string; desc: string }[] = [
  { id: 'off', label: '关闭', desc: '直接输出，不开启思考' },
  { id: 'fast', label: '快速', desc: '轻量思考，响应更快' },
  { id: 'expert', label: '专家', desc: '深度推理，复杂任务更稳' },
];
