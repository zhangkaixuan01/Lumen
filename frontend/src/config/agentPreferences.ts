/* ==========================================================================
   Lightweight Agent Base Models, DeepSeek Thinking Effort & Media Quality Tier
   Separated from `@/config/models` so the unauthenticated landing / preferences
   entry bundle does not pull heavy canvas node model lists or Lucide icons.
   ========================================================================== */

export type AgentModelSpec =
  | 'deepseek:deepseek-v4-pro'
  | 'deepseek:deepseek-flash'
  | 'volcengine:doubao-seed-evolving';
export type DeepSeekThinkingEffort = 'auto' | 'none' | 'low' | 'high' | 'max';

export interface AgentModelOption {
  id: AgentModelSpec;
  label: string;
  displayLabel: string;
  shortLabel: string;
  desc: string;
  descTw: string;
  descEn: string;
}

export const AGENT_MODEL_OPTIONS: AgentModelOption[] = [
  {
    id: 'deepseek:deepseek-flash',
    label: 'deepseek-flash',
    displayLabel: 'DeepSeek Flash',
    shortLabel: 'Flash',
    desc: '高速低延迟敏捷响应',
    descTw: '高速低延遲敏捷響應',
    descEn: 'Fast low-latency response',
  },
  {
    id: 'deepseek:deepseek-v4-pro',
    label: 'deepseek-v4-pro',
    displayLabel: 'DeepSeek V4 Pro',
    shortLabel: 'V4 Pro',
    desc: '旗舰深度推理与复杂画布任务拆解',
    descTw: '旗艦深度推理與複雜畫布任務拆解',
    descEn: 'Flagship reasoning & complex planning',
  },
  {
    id: 'volcengine:doubao-seed-evolving',
    label: 'doubao-seed-evolving',
    displayLabel: 'Doubao Seed',
    shortLabel: 'Seed Evolving',
    desc: '火山方舟 1M 全模态持续进化推理主脑',
    descTw: '火山方舟 1M 全模態持續進化推理主腦',
    descEn: 'Volcengine Ark 1M omni-modal evolving agent brain',
  },
];

export function isVolcengineAgentModel(model?: unknown): boolean {
  return (
    typeof model === 'string' &&
    (model.trim().toLowerCase().startsWith('volcengine:') ||
      model.trim().toLowerCase().includes('doubao-seed-evolving'))
  );
}

export function isAgentProviderConfigured(
  agentModel: unknown,
  status: { deepseekEnabled?: boolean; arkEnabled?: boolean },
): boolean {
  return Boolean(isVolcengineAgentModel(agentModel) ? status.arkEnabled : status.deepseekEnabled);
}

export interface BasicAgentProviderStatus {
  loaded?: boolean;
  deepseekEnabled?: boolean;
  arkEnabled?: boolean;
}

let _registeredAgentProviderStatusGetter:
  | (() => BasicAgentProviderStatus | null | undefined)
  | null = null;

export function registerAgentProviderStatusGetter(
  getter: () => BasicAgentProviderStatus | null | undefined,
): void {
  _registeredAgentProviderStatusGetter = getter;
}

export function getRegisteredAgentProviderStatus(): BasicAgentProviderStatus | null | undefined {
  return _registeredAgentProviderStatusGetter ? _registeredAgentProviderStatusGetter() : null;
}

export function resolvePreferredDefaultAgentModel(
  status?: BasicAgentProviderStatus | null,
): AgentModelSpec {
  if (status?.loaded && !status.deepseekEnabled && status.arkEnabled) {
    return 'volcengine:doubao-seed-evolving';
  }
  return DEFAULT_AGENT_MODEL;
}

export interface AgentThinkingOption {
  id: DeepSeekThinkingEffort;
  label: string;
  labelTw: string;
  shortLabel: string;
  shortLabelTw: string;
  labelEn: string;
  desc: string;
  descTw: string;
  descEn: string;
  bars: 0 | 1 | 2 | 3;
}

export const AGENT_THINKING_OPTIONS: AgentThinkingOption[] = [
  {
    id: 'auto',
    label: '智能自适应',
    labelTw: '智慧自適應',
    shortLabel: '自动',
    shortLabelTw: '自動',
    labelEn: 'Auto',
    desc: '按任务复杂度自动调节推理深度（推荐默认）',
    descTw: '按任務複雜度自動調節推理深度（推薦預設）',
    descEn: 'Adapt reasoning depth automatically by task complexity (default)',
    bars: 2,
  },
  {
    id: 'none',
    label: '关闭',
    labelTw: '關閉',
    shortLabel: '关',
    shortLabelTw: '關',
    labelEn: 'None',
    desc: '关闭思考模式，直接输出',
    descTw: '關閉思考模式，直接輸出',
    descEn: 'Disable thinking mode for immediate output',
    bars: 0,
  },
  {
    id: 'low',
    label: '低',
    labelTw: '低',
    shortLabel: '低',
    shortLabelTw: '低',
    labelEn: 'Low',
    desc: '轻量思考，快速响应',
    descTw: '輕量思考，快速響應',
    descEn: 'Light reasoning with fast response',
    bars: 1,
  },
  {
    id: 'high',
    label: '高',
    labelTw: '高',
    shortLabel: '高',
    shortLabelTw: '高',
    labelEn: 'High',
    desc: '深度思考推理',
    descTw: '深度思考推理',
    descEn: 'Deep reasoning for multi-step tasks',
    bars: 2,
  },
  {
    id: 'max',
    label: '最大',
    labelTw: '最大',
    shortLabel: '极高',
    shortLabelTw: '極高',
    labelEn: 'Max',
    desc: '最高强度深度推理',
    descTw: '最高強度深度推理',
    descEn: 'Maximum reasoning effort for complex planning',
    bars: 3,
  },
];

export const DEFAULT_AGENT_MODEL: AgentModelSpec = 'deepseek:deepseek-flash';
export const DEFAULT_AGENT_THINKING: DeepSeekThinkingEffort = 'auto';
export const DEFAULT_AGENT_WEB_SEARCH = false;

export type MediaQualityTier = 'auto' | 'economy' | 'quality';

export interface MediaQualityTierOption {
  id: MediaQualityTier;
  label: string;
  labelTw: string;
  shortLabel: string;
  shortLabelTw: string;
  labelEn: string;
  shortLabelEn: string;
  desc: string;
  descTw: string;
  descEn: string;
}

export const MEDIA_QUALITY_TIER_OPTIONS: MediaQualityTierOption[] = [
  {
    id: 'auto',
    label: '智能分层',
    labelTw: '智慧分層',
    shortLabel: '分层',
    shortLabelTw: '分層',
    labelEn: 'Smart Tier',
    shortLabelEn: 'Auto',
    desc: '批量分镜与初版试动态自动用 Flash 省钱，角色卡与多参精修上旗舰',
    descTw: '批次分鏡與初版試動態自動用 Flash 省錢，角色卡與多參精修上旗艦',
    descEn: 'Flash for storyboard drafts & previews, Flagship for anchors & HD',
  },
  {
    id: 'economy',
    label: '省钱优先',
    labelTw: '省錢優先',
    shortLabel: '省钱',
    shortLabelTw: '省錢',
    labelEn: 'Economy (Flash)',
    shortLabelEn: 'Flash',
    desc: '默认采用 Seedream 5.0 Flash / Seedance 2.5 Flash，极速低成本',
    descTw: '預設採用 Seedream 5.0 Flash / Seedance 2.5 Flash，極速低成本',
    descEn: 'Default to Flash image & video models for lowest cost & fast speed',
  },
  {
    id: 'quality',
    label: '画质优先',
    labelTw: '畫質優先',
    shortLabel: '旗舰',
    shortLabelTw: '旗艦',
    labelEn: 'Flagship Quality',
    shortLabelEn: 'Pro',
    desc: '默认采用 Seedream 5.5 / Seedance 2.5 旗舰模型，追求最高画质上限',
    descTw: '預設採用 Seedream 5.5 / Seedance 2.5 旗艦模型，追求最高畫質上限',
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
  labelTw: string;
  shortLabel: string;
  shortLabelTw: string;
  labelEn: string;
  shortLabelEn: string;
  desc: string;
  descTw: string;
  descEn: string;
}

export const GENERATION_MODE_OPTIONS: GenerationModeOption[] = [
  {
    id: 'smart',
    label: '生成前确认',
    labelTw: '生成前確認',
    shortLabel: '确认',
    shortLabelTw: '確認',
    labelEn: 'Confirm First',
    shortLabelEn: 'Confirm',
    desc: 'Agent 搭好节点与提示词后先弹勾选确认卡，可自由全选、单选或跳过（推荐默认）',
    descTw: 'Agent 搭好節點與提示詞後先彈勾選確認卡，可自由全選、單選或跳過（推薦預設）',
    descEn: 'Always ask before paid media generation with per-node checkboxes & cost estimates',
  },
  {
    id: 'manual',
    label: '仅写参数（手动）',
    labelTw: '僅寫參數（手動）',
    shortLabel: '手动',
    shortLabelTw: '手動',
    labelEn: 'Manual Only',
    shortLabelEn: 'Manual',
    desc: 'Agent 只建节点并写好提示词与参数，完全由你在画布节点上按需点击生成',
    descTw: 'Agent 只建節點並寫好提示詞與參數，完全由你在畫布節點上按需點擊生成',
    descEn: 'Agent prepares nodes and prompts only; click Generate manually on canvas',
  },
  {
    id: 'auto',
    label: '全自动生成',
    labelTw: '全自動生成',
    shortLabel: '自动',
    shortLabelTw: '自動',
    labelEn: 'Full Auto',
    shortLabelEn: 'Auto',
    desc: '跳过确认卡，自动拆解并连续发起生图、生视频、生音频任务推进到底',
    descTw: '跳過確認卡，自動拆解並連續發起生圖、生影片、生音訊任務推進到底',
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
