import type { ReceptionMessage } from '@/types/canvas';

// Do not echo provider payloads, URLs, headers or request bodies into a diagnostic.
export function agentErrorText(raw: string, code = '') {
  const value = code + ' ' + raw;
  if (/budget_exceeded|预算上限|预算不足/i.test(value)) return '已达到本次任务的预算限制。请减少生成项或调整预算后再试。';
  if (/insufficient_balance|余额不足|\b402\b|_402/i.test(value)) return '模型账户余额不足，请检查服务商余额或切换模型。';
  if (/invalid_api_key|missing_\w*key|(?:^|\D)40[13](?:\D|$)|鉴权失败|unauthori[sz]ed/i.test(value)) {
    return '模型服务未授权，请在设置中检查 API Key 和模型访问权限。';
  }
  if (/rate_limit|(?:^|\D)429(?:\D|$)|quota|限流|额度不足/i.test(value)) return '服务请求受限，请检查可用额度或稍后再试。';
  if (/timeout|timed out|超时|(?:^|\D)(408|504)(?:\D|$)/i.test(value)) return '等待服务响应超时。请先检查画布和用量，再决定是否重试。';
  if (/(?:^|\D)(400|422)(?:\D|$)|invalid_request/i.test(value)) return '模型未接受这次请求，请检查输入内容、参考素材和模型参数。';
  if (/status_code|model_name|body\s*[:=]|https?:|[{}]|bearer\s|api[_ -]?key\s*[:=]|sk-[a-z0-9]{8}|traceback/i.test(value)) {
    return '模型服务暂时未完成请求。请检查服务配置或稍后再试。';
  }
  return raw || '本次任务未完成，请稍后再试。';
}

// A full replay can duplicate already finished work. Keep partial results visible.
export function hasRetainedWork(message?: ReceptionMessage) {
  return Boolean(message?.changesetSummary?.total || message?.generationOutcomes?.completed);
}

// Collapse only explicitly related attempts. Identical text alone never links two requests.
export function groupRetryHistory(messages: ReceptionMessage[]) {
  if (!messages.some((m) => m.retryOf)) return messages;
  const out: ReceptionMessage[] = [];
  const failures = new Map<string, number>();
  for (const message of messages) {
    const failureKey = message.runId || message.launchId;
    if (message.isError && failureKey) failures.set(failureKey, out.length);
    if (message.role !== 'user' || !message.retryOf || message.isOptimistic) {
      out.push(message);
      continue;
    }
    const idx = failures.get(message.retryOf);
    const error = idx === undefined ? undefined : out[idx];
    if (idx === undefined || !error?.isError) {
      out.push(message);
      continue;
    }
    failures.delete(message.retryOf);
    const original = out[idx - 1];
    const reason = agentErrorText(error.content, error.errorCode);
    if (idx === out.length - 1 && original?.role === 'user' && original.content === message.content &&
        !error.changesetSummary?.total && !Object.values(error.generationOutcomes ?? {}).some(Boolean)) {
      out.splice(idx - 1, 2, { ...message, retryHistory: [...(original.retryHistory ?? []), reason] });
    } else {
      out[idx] = { ...error, supersededError: true };
      out.push(message);
    }
  }
  return out;
}
