import { useCanvasStore } from '@/store/useCanvasStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import { taskProgressSummary } from '@/lib/taskProgress';
import { generationOutcomeParts } from './chatHelpers';

// One live region for both layouts. Token, timer and percentage changes don't
// alter the selected string and cannot interrupt a reader reviewing the thread.
export function RunStatusAnnouncement() {
  const thread = useCanvasStore(s => s.activeThreadId);
  const status = useRuntimeStore(s => {
    if (!thread) return '';
    const run = s.activeRunsByThread[thread];
    if (run) {
      if (run.status === 'waiting_approval') return '等待确认';
      const { label } = taskProgressSummary(s.taskBoard.filter(t => t.runId === run.runId));
      return label || (run.status === 'waiting_generation' ? '等待生成' : 'Agent 正在处理');
    }
    const banner = s.composerBanner;
    if (banner?.kind === 'completed' && banner.threadId === thread) {
      return generationOutcomeParts(banner.generationOutcomes).join(' · ') || '本轮 ' + banner.count + ' 项变更';
    }
    const card = s.floatingAgentCard;
    if (card?.threadId === thread) {
      return generationOutcomeParts(card.generationOutcomes).join(' · ') || 'Agent 已回复';
    }
    return '';
  });
  return <span role="status" aria-atomic="true" className="sr-only">{status}</span>;
}
