import { useCanvasStore } from '@/store/useCanvasStore';
import { useTeamStore } from '@/store/useTeamStore';

export function resolveActiveCanvasUploadSpace(): {
  spaceType: 'personal' | 'team';
  teamId: string | null;
} {
  const { activeSpaceType, activeCanvasId, canvases } = useCanvasStore.getState();
  if (activeSpaceType !== 'team') {
    return { spaceType: 'personal', teamId: null };
  }
  const { activeTeamId, teams } = useTeamStore.getState();
  const activeCanvasTeamId = canvases.find((c) => c.id === activeCanvasId)?.team_id;
  const resolvedTeamId =
    (activeCanvasTeamId && activeCanvasTeamId.trim()) ||
    (activeTeamId && activeTeamId.trim()) ||
    teams.find((t) => t.is_default)?.id ||
    teams[0]?.id ||
    null;

  if (!resolvedTeamId) {
    return { spaceType: 'personal', teamId: null };
  }
  return { spaceType: 'team', teamId: resolvedTeamId };
}
