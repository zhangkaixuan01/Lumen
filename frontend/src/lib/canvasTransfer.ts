import type { SpaceType } from '@/types/canvas';

/** Team and project owners can organize a member's work within the team only. */
export function canTransferCanvas(
  from: SpaceType,
  ownerId?: string | null,
  userId?: string | null,
) {
  return from === 'personal' || Boolean(userId && ownerId === userId);
}
