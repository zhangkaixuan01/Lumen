import { isAgentProviderConfigured, isVolcengineAgentModel, type BasicAgentProviderStatus } from '@/config/agentPreferences';
import { usePreferencesStore } from '@/store/usePreferencesStore';
import { localeText } from './localeText';

// Initial status contains optimistic display defaults. Only a completed settings
// read can authorize continuing a request with the chosen provider.
export function agentSetupHint(model: string, status?: BasicAgentProviderStatus) {
  const locale = usePreferencesStore.getState().locale;
  if (!status?.loaded) {
    return localeText(locale, '尚未确认模型服务配置，请检查后继续', '尚未確認模型服務設定，請檢查後繼續',
      'Model settings are not confirmed yet. Review them before continuing.');
  }
  if (isAgentProviderConfigured(model, status)) return '';
  const provider = isVolcengineAgentModel(model) ? 'Volcengine Ark' : 'DeepSeek';
  return localeText(locale,
    `请先配置 ${provider} API Key，保存后点击「继续本次创作」发送`,
    `請先設定 ${provider} API Key，儲存後點選「繼續本次創作」傳送`,
    `Set up your ${provider} API key, save it, then choose “Continue creation” to send.`);
}
