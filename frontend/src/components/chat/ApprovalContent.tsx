import {
  estimateGenerationCostCny,
  getVideoModelCapabilities,
  isMiniMaxSpeechModel,
  isSeedanceVideoModel,
  isSpokenAudioRequest,
  isVerbatimTtsAudioTarget,
  resolveAudioPromptForModelSwitch,
} from '@/config/models';
import { coerceParamBool } from '@/lib/mediaParams';
import { formatCostCny } from './chatHelpers';
import type { TaskBoardItem } from '@/types/canvas';

export function spokenScriptTooLong(model: string, prompt?: string) {
  return isMiniMaxSpeechModel(model) && Boolean(prompt && prompt.length > 10_000 && Array.from(prompt).length > 10_000);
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
      <p className="mt-1 ml-6 text-[11px] text-fg-muted">
        {videoHint}
      </p>
    );
  }
  if (purpose !== 'voice') return null;
  const verbatim = isVerbatimTtsAudioTarget(model, purpose);
  const warning = !prompt ? '未填写朗读内容' :
    spokenScriptTooLong(model, prompt) ? '单次朗读最多 10000 字符，请拆分台词' :
    verbatim && prompt === title.trim() ? '内容与节点标题相同，请核对台词' : '';
  return (
    <div className="mt-1.5 ml-6 rounded-lg bg-control/70 p-2 text-[11px] text-fg-muted">
      <div>{verbatim ? '朗读原文' : '生成提示词'} · {Array.from(prompt ?? '').length} 字符</div>
      {prompt && <p className="mt-1 max-h-28 overflow-auto whitespace-pre-wrap break-words text-[12px] text-fg">{prompt}</p>}
      {warning && <strong className="text-warn">{warning}</strong>}
    </div>
  );
}
