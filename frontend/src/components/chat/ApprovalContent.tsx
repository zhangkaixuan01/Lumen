import {
  estimateGenerationCostCny,
  getVideoModelCapabilities,
  audioLengthWarning,
  isSeedanceVideoModel,
  isSpokenAudioRequest,
  isVerbatimTtsAudioTarget,
  isWan22S2vModel,
  resolveAudioPromptForModelSwitch,
} from '@/config/models';
import { coerceParamBool } from '@/lib/mediaParams';
import { formatCostCny } from './chatHelpers';
import type { TaskBoardItem } from '@/types/canvas';

export function spokenScriptTooLong(model: string, prompt?: string, params: Record<string, unknown> = {}) {
  const purpose = String(params.audio_task_type || params.purpose || '');
  return Boolean(audioLengthWarning(model, prompt, purpose, true));
}

export function approvalPrompt(
  task: TaskBoardItem & { prompt?: string; instruction?: string },
  params: Record<string, unknown>,
  nodePrompt?: string,
  model?: string,
): string {
  // An explicitly cleared draft must not silently fall back to the old task.
  const raw = String(nodePrompt ?? (task.prompt || task.instruction || params.prompt || params.text || '')).trim();
  if (!model || !isSpokenAudioRequest(model, params)) return raw;
  const purpose = String(params.purpose || (params.audio_task_type === 'generate' ? '' : params.audio_task_type) || '');
  // Reuse the model switch sanitizer, but never populate its per-node undo cache on render.
  return resolveAudioPromptForModelSwitch('', model, purpose, raw).nextPrompt;
}

export function videoEstimateHint(model: string, params: Record<string, unknown>) {
  if (isWan22S2vModel(model)) {
    const seconds = Number(params.audio_drive_duration);
    if (seconds > 20) return `驱动音频 ${seconds} 秒，已按模型上限 20 秒暂估，请核对素材。`;
    return seconds > 0
      ? `按驱动音频 ${seconds} 秒估算，以实际用量为准。`
      : '驱动音频时长未知，当前为暂估价，执行前会重新核价。';
  }
  const auto = ['-1', 'auto', 'adaptive'].includes(String(params.duration).trim().toLowerCase());
  const mode = String(params.omni_reference_task_type || params.video_mode || '').trim().toLowerCase();
  const hasSource = coerceParamBool(params.video_input) || ['edit', 'extend'].includes(mode) ||
    [params.reference_video_url, params.reference_videos, params.reference_video_urls]
      .some(value => Array.isArray(value) ? value.length : Boolean(value));
  const unknownInput = hasSource && !(Number(params.reference_video_duration) > 0);
  if (isSeedanceVideoModel(model)) {
    if (unknownInput) return '参考视频时长未知，暂按生成时长估算。实际费用可能更高。';
    if (auto && mode !== 'edit') {
      const { minDuration, maxDuration } = getVideoModelCapabilities(model);
      const quote = (duration: number) =>
        formatCostCny(estimateGenerationCostCny('video', model, { ...params, duration }));
      return `自动时长按 ${minDuration}–${maxDuration} 秒估算约 ¥${quote(minDuration)}–¥${quote(maxDuration)}，以实际用量为准。`;
    }
  }
  return '按当前规格预估，最终费用取决于实际用量。';
}

export function ApprovalContent({ model, prompt, title, purpose, isVideo, videoHint }: {
  model: string;
  prompt?: string;
  title: string;
  purpose?: string;
  isVideo: boolean;
  videoHint?: string;
}) {
  if (isVideo) {
    return (
      <p className="mt-1 ml-6 text-caption text-fg-muted">
        {videoHint}
      </p>
    );
  }
  const lengthWarning = audioLengthWarning(model, prompt, purpose, true);
  if (purpose !== 'voice' && !lengthWarning) return null;
  const verbatim = isVerbatimTtsAudioTarget(model, purpose);
  const warning = !prompt ? '未填写朗读内容' :
    lengthWarning ? lengthWarning :
    verbatim && prompt === title.trim() ? '内容与节点标题相同，请核对台词' : '';
  return (
    <div className="mt-1.5 ml-6 rounded-lg bg-control/50 p-2 text-caption text-fg-muted">
      <div>{verbatim ? '朗读原文' : '生成提示词'} · {Array.from(prompt ?? '').length} 字符</div>
      {prompt && <p className="mt-1 max-h-28 overflow-auto whitespace-pre-wrap break-words text-caption text-fg">{prompt}</p>}
      {warning && <strong className="text-warn">{warning}</strong>}
    </div>
  );
}
