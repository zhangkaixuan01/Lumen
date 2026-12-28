import { useState } from 'react';
import { reviewPlan, type DispatchCommentsToAgentOptions } from '@/lib/reviewPlan';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import { useCopy } from '@/lib/localeText';
import { GENERATION_MODE_OPTIONS } from '@/config/agentPreferences';
import { ConfirmDialogModal } from './ConfirmDialogModal';

export function useReviewDispatch() {
  const [pending, setPending] = useState<DispatchCommentsToAgentOptions | null>(null);
  const copy = useCopy();
  const askAgent = (options: DispatchCommentsToAgentOptions) => {
    setPending({ ...options, reviewed: reviewPlan(options).snapshot });
  };
  const plan = pending && reviewPlan(pending);
  const mode = GENERATION_MODE_OPTIONS.find((o) => o.id === plan?.mode);
  const ready = plan?.valid && plan.snapshot === pending?.reviewed;
  const targets = plan?.names.join(' · ') || copy('画布', '畫布', 'Canvas');
  const reviewDialog = pending && mode && (
    <ConfirmDialogModal
      open
      danger={false}
      title={copy('确认交给 Agent', '確認交給 Agent', 'Send to Agent?')}
      description={
        ready
          ? [
              targets,
              pending.comments.map((c) => c.text).join('\n'),
              copy(mode.label, mode.labelTw, mode.labelEn),
              copy(mode.desc, mode.descTw, mode.descEn),
              copy(
                'Agent 对话可能产生费用。取消后已发布的评论仍保留。',
                'Agent 對話可能產生費用。取消後已發布的評論仍保留。',
                'Agent calls may incur costs. Published comments stay if you cancel.',
              ),
            ].join('\n\n')
          : copy(
              '目标已变化，请重新核对',
              '目標已變更，請重新核對',
              'The request changed. Review it again.',
            )
      }
      confirmDisabled={!ready}
      cancelLabel={copy('取消', '取消', 'Cancel')}
      confirmLabel={copy('确认发送', '確認傳送', 'Send')}
      onCancel={() => setPending(null)}
      onConfirm={() => {
        setPending(null);
        void import('@/lib/dispatchCommentToAgent')
          .then(({ dispatchCommentsToAgent }) => dispatchCommentsToAgent(pending))
          .catch(() =>
            useRuntimeStore
              .getState()
              .showToast(
                copy(
                  '无法提交批注，请重试',
                  '無法提交註解，請重試',
                  'Could not submit comments. Please retry.',
                ),
                'warning',
              ),
          );
      }}
    />
  );
  return { askAgent, reviewDialog };
}
