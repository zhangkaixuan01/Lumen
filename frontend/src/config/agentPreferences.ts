/* ==========================================================================
   Lightweight Agent Base Models, DeepSeek Thinking Effort & Media Quality Tier
   Separated from `@/config/models` so the unauthenticated landing / preferences
   entry bundle does not pull heavy canvas node model lists or Lucide icons.
   ========================================================================== */

export type AgentModelSpec = 'deepseek:deepseek-v4-pro' | 'deepseek:deepseek-flash';
export type DeepSeekThinkingEffort = 'auto' | 'none' | 'low' | 'high' | 'max';

export interface AgentModelOption {
  id: AgentModelSpec;
  label: string;
  shortLabel: string;
  desc: string;
  descEn: string;
}

export const AGENT_MODEL_OPTIONS: AgentModelOption[] = [
  {
    id: 'deepseek:deepseek-flash',
    label: 'deepseek-flash',
    shortLabel: 'Flash',
    desc: '高速低延迟敏捷响应',
    descEn: 'Fast low-latency response',
  },
  {
    id: 'deepseek:deepseek-v4-pro',
    label: 'deepseek-v4-pro',
    shortLabel: 'V4 Pro',
    desc: '旗舰深度推理与复杂画布任务拆解',
    descEn: 'Flagship reasoning & complex planning',
  },
];

export interface AgentThinkingOption {
  id: DeepSeekThinkingEffort;
  label: string;
  shortLabel: string;
  labelEn: string;
  desc: string;
  bars: 0 | 1 | 2 | 3;
}

export const AGENT_THINKING_OPTIONS: AgentThinkingOption[] = [
  {
    id: 'auto',
    label: '智能自适应',
    shortLabel: '自动',
    labelEn: 'Auto',
    desc: '按任务复杂度自动调节推理深度（推荐默认）',
    bars: 2,
  },
  { id: 'none', label: '关闭', shortLabel: '关', labelEn: 'None', desc: '关闭思考模式，直接输出', bars: 0 },
  { id: 'low', label: '低', shortLabel: '低', labelEn: 'Low', desc: '轻量思考，快速响应', bars: 1 },
  { id: 'high', label: '高', shortLabel: '高', labelEn: 'High', desc: '深度思考推理', bars: 2 },
  { id: 'max', label: '最大', shortLabel: '极高', labelEn: 'Max', desc: '最高强度深度推理', bars: 3 },
];

export const DEFAULT_AGENT_MODEL: AgentModelSpec = 'deepseek:deepseek-flash';
export const DEFAULT_AGENT_THINKING: DeepSeekThinkingEffort = 'auto';
export const DEFAULT_AGENT_WEB_SEARCH = false;

export type MediaQualityTier = 'auto' | 'economy' | 'quality';

export interface MediaQualityTierOption {
  id: MediaQualityTier;
  label: string;
  shortLabel: string;
  labelEn: string;
  shortLabelEn: string;
  desc: string;
  descEn: string;
}

export const MEDIA_QUALITY_TIER_OPTIONS: MediaQualityTierOption[] = [
  {
    id: 'auto',
    label: '智能分层',
    shortLabel: '分层',
    labelEn: 'Smart Tier',
    shortLabelEn: 'Auto',
    desc: '批量分镜与初版试动态自动用 Flash 省钱，角色卡与多参精修上旗舰',
    descEn: 'Flash for storyboard drafts & previews, Flagship for anchors & HD',
  },
  {
    id: 'economy',
    label: '省钱优先',
    shortLabel: '省钱',
    labelEn: 'Economy (Flash)',
    shortLabelEn: 'Flash',
    desc: '默认采用 Seedream 5.0 Flash / Seedance 2.5 Flash，极速低成本',
    descEn: 'Default to Flash image & video models for lowest cost & fast speed',
  },
  {
    id: 'quality',
    label: '画质优先',
    shortLabel: '旗舰',
    labelEn: 'Flagship Quality',
    shortLabelEn: 'Pro',
    desc: '默认采用 Seedream 5.5 / Seedance 2.5 旗舰模型，追求最高画质上限',
    descEn: 'Default to flagship Seedream 5.5 & Seedance 2.5 models',
  },
];

export const DEFAULT_MEDIA_QUALITY_TIER: MediaQualityTier = 'auto';

export function normalizeMediaQualityTier(raw: unknown): MediaQualityTier {
  if (typeof raw !== 'string') return 'auto';
  const s = raw.trim().toLowerCase();
  if (s === 'economy' || s === 'flash' || s === 'fast' || s === 'lite') return 'economy';
  if (s === 'quality' || s === 'flagship' || s === 'pro') return 'quality';
  return 'auto';
}

export type GenerationModeSpec = 'smart' | 'manual' | 'auto';

export interface GenerationModeOption {
  id: GenerationModeSpec;
  label: string;
  shortLabel: string;
  labelEn: string;
  shortLabelEn: string;
  desc: string;
  descEn: string;
}

export const GENERATION_MODE_OPTIONS: GenerationModeOption[] = [
  {
    id: 'smart',
    label: '生成前确认',
    shortLabel: '确认',
    labelEn: 'Confirm First',
    shortLabelEn: 'Confirm',
    desc: 'Agent 搭好节点与提示词后先弹勾选确认卡，可自由全选、单选或跳过（推荐默认）',
    descEn: 'Always ask before paid media generation with per-node checkboxes & cost estimates',
  },
  {
    id: 'manual',
    label: '仅写参数（手动）',
    shortLabel: '手动',
    labelEn: 'Manual Only',
    shortLabelEn: 'Manual',
    desc: 'Agent 只建节点并写好提示词与参数，完全由你在画布节点上按需点击生成',
    descEn: 'Agent prepares nodes and prompts only; click Generate manually on canvas',
  },
  {
    id: 'auto',
    label: '全自动生成',
    shortLabel: '自动',
    labelEn: 'Full Auto',
    shortLabelEn: 'Auto',
    desc: '跳过确认卡，自动拆解并连续发起生图、生视频、生音频任务推进到底',
    descEn: 'Skip approval cards and automatically execute all generated media steps',
  },
];

export const DEFAULT_GENERATION_MODE: GenerationModeSpec = 'smart';

export function normalizeGenerationMode(raw: unknown): GenerationModeSpec {
  if (typeof raw !== 'string') return DEFAULT_GENERATION_MODE;
  const s = raw.trim().toLowerCase();
  if (s === 'manual') return 'manual';
  if (s === 'auto') return 'auto';
  return 'smart';
}
