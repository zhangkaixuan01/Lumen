import { create, type StoreApi, type UseBoundStore } from 'zustand';
import { createTeamApi, deleteTeamApi, fetchTeamsApi, updateTeamApi } from '@/lib/api';
import {
  safeStorageGet,
  safeStorageRemove,
  safeStorageSet,
} from '@/lib/safeStorage';
import { getOrCreateDevSingleton } from '@/store/devSingleton';
import type { TeamItem } from '@/types/canvas';

const ACTIVE_TEAM_STORAGE_KEY = 'lumen_active_team_id';

function readStoredTeamId(): string {
  return safeStorageGet(ACTIVE_TEAM_STORAGE_KEY) || '';
}

function persistTeamId(teamId: string): void {
  if (teamId) {
    safeStorageSet(ACTIVE_TEAM_STORAGE_KEY, teamId);
  } else {
    safeStorageRemove(ACTIVE_TEAM_STORAGE_KEY);
  }
}

interface TeamStoreState {
  teams: TeamItem[];
  activeTeamId: string;

  loadTeams: () => Promise<TeamItem[]>;
  setActiveTeamId: (teamId: string) => void;
  createTeam: (name: string) => Promise<TeamItem>;
  renameTeam: (teamId: string, name: string) => Promise<TeamItem>;
  deleteTeam: (teamId: string) => Promise<void>;
  resetTeams: () => void;
}

export const useTeamStore: UseBoundStore<StoreApi<TeamStoreState>> =
  getOrCreateDevSingleton('useTeamStore', () =>
    create<TeamStoreState>()((set, get) => ({
      teams: [],
      activeTeamId: readStoredTeamId(),

      loadTeams: async () => {
        const list = await fetchTeamsApi();
        const curId = get().activeTeamId;
        const validCurrent = list.find((t) => t.id === curId);
        const fallback = list.find((t) => t.is_default) ?? list[0];
        const resolvedId = validCurrent?.id ?? fallback?.id ?? '';
        persistTeamId(resolvedId);
        set({
          teams: list,
          activeTeamId: resolvedId,
        });
        return list;
      },

      setActiveTeamId: (teamId) => {
        persistTeamId(teamId);
        set({ activeTeamId: teamId });
      },

      createTeam: async (name) => {
        const created = await createTeamApi(name);
        persistTeamId(created.id);
        set((s) => ({
          teams: [...s.teams, created],
          activeTeamId: created.id,
        }));
        return created;
      },

      renameTeam: async (teamId, name) => {
        const updated = await updateTeamApi(teamId, name);
        set((s) => ({
          teams: s.teams.map((t) => (t.id === teamId ? updated : t)),
        }));
        return updated;
      },

      deleteTeam: async (teamId) => {
        await deleteTeamApi(teamId);
        set((s) => {
          const remaining = s.teams.filter((t) => t.id !== teamId);
          let nextActiveId = s.activeTeamId;
          if (nextActiveId === teamId) {
            const def = remaining.find((t) => t.is_default) ?? remaining[0];
            nextActiveId = def?.id ?? '';
            persistTeamId(nextActiveId);
          }
          return {
            teams: remaining,
            activeTeamId: nextActiveId,
          };
        });
      },

      resetTeams: () => {
        persistTeamId('');
        set({ teams: [], activeTeamId: '' });
      },
    })),
  );
