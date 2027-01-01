import { resultForEntry } from '@/lib/workspaceHistory';
import { useEffect, useState, type ReactNode } from 'react';
import { safeSessionGet, safeSessionSet } from '@/lib/safeStorage';
import { useCopy } from '@/lib/localeText';
import { useTeamStore } from '@/store/useTeamStore';
import { useAuthStore } from '@/store/useAuthStore';
import { useNavigationStore } from '@/store/useNavigationStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';

const key = (id: string) => 'lumen:workspace:' + id;

export function rememberLocation(userId: string, team: string | null, folder?: string) {
  safeSessionSet(key(userId), JSON.stringify({ team, folder }));
}

export function readLocation(id: string) {
  try {
    const value = JSON.parse(safeSessionGet(key(id)) || 'null');
    return {
      team: typeof value?.team === 'string' ? value.team : '',
      folder: typeof value?.folder === 'string' ? value.folder : '',
    };
  } catch {
    return { team: '', folder: '' };
  }
}

// Validate a return entry first. A fresh #workspace load only restores the tab location.
export function WorkspaceResume({ children }: { children: ReactNode }) {
  const restore = useNavigationStore((s) => s.restoreWorkspace);
  const userId = useAuthStore((s) => s.user?.id);
  const [failed, setFailed] = useState(false);
  const copy = useCopy();
  const lost = copy(
    '已无法访问原团队，已返回个人空间',
    '已無法存取原團隊，已返回個人空間',
    'Previous team unavailable. Back in your personal space.',
  );
  // The team picker may fall back to a different team when a notification or
  // focus refresh removes membership. Never silently change the content scope.
  useEffect(
    () =>
      useTeamStore.subscribe((next, previous) => {
        const location = useNavigationStore.getState();
        const prior = previous.activeTeamId;
        if (
          !userId ||
          useAuthStore.getState().user?.id !== userId ||
          location.currentView !== 'workspace' ||
          location.workspaceSpace !== 'team' ||
          location.restoreWorkspace ||
          !prior ||
          previous.teams === next.teams
        )
          return;
        if (
          previous.teams.some((team) => team.id === prior) &&
          !next.teams.some((team) => team.id === prior)
        ) {
          location.setWorkspaceSpace('personal');
          useRuntimeStore.getState().showToast(lost, 'warning');
        }
      }),
    [userId, lost],
  );

  useEffect(() => {
    if (!userId || !restore || failed) return;
    let live = true;
    const current = () =>
      live &&
      useAuthStore.getState().user?.id === userId &&
      useNavigationStore.getState().restoreWorkspace;
    const resume = async () => {
      const { team, folder } = resultForEntry(userId) ?? readLocation(userId);
      const teams = team ? await useTeamStore.getState().loadTeams() : [];
      if (!current()) return;
      const allowed = !team || teams.some((t) => t.id === team);
      if (!allowed) useRuntimeStore.getState().showToast(lost, 'warning');
      if (team && allowed) useTeamStore.getState().setActiveTeamId(team);
      useNavigationStore.setState({
        workspaceSpace: team && allowed ? 'team' : 'personal',
        workspaceFolder: folder && allowed ? { id: folder, name: '…' } : null,
        workspaceFolderCanEdit: !folder || !allowed,
        restoreWorkspace: false,
      });
    };
    void resume().catch(() => {
      if (current()) setFailed(true);
    });
    return () => {
      live = false;
    };
  }, [userId, restore, failed, lost]);
  if (!restore || !userId) return children;
  return (
    <main className="grid h-dvh place-items-center bg-canvas text-sm text-fg">
      {failed ? (
        <button onClick={() => setFailed(false)}>
          {copy('恢复工作空间失败，重试', '無法恢復工作空間，重試', 'Retry loading workspace')}
        </button>
      ) : (
        <span role="status">
          {copy('正在恢复工作空间…', '正在恢復工作空間…', 'Restoring workspace…')}
        </span>
      )}
    </main>
  );
}
