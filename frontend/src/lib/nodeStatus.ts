import type { NodeStatus } from '@/types/canvas';

export function searchStatus(
  status: NodeStatus | undefined,
  pending: boolean,
): 'review' | 'failed' | 'busy' | undefined {
  if (pending || status === 'needs_review') return 'review';
  if (status === 'failed') return 'failed';
  if (status === 'generating' || status === 'planning' || status === 'queued') return 'busy';
}
