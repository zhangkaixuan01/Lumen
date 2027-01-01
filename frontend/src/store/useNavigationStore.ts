import { clearWorkspaceHistory, navigateWorkspace } from '@/lib/workspaceHistory';
import { create, type StoreApi, type UseBoundStore } from 'zustand';
import { preloadCanvasStudioChunks } from '@/lib/preloadStudio';
import { getCanvasStoreState } from '@/store/canvasStoreRegistry';
import { getOrCreateDevSingleton } from '@/store/devSingleton';
import type { CanvasSummary, SpaceType } from '@/types/canvas';

export type AppView =
  | 'home'
  | 'auth'
  | 'workspace'
  | 'canvas'
  | 'shared'
  | 'audit'
  | 'admin_evals';

export type WorkspaceFolderRef = { id: string; name: string } | null;

export type OpenCanvasFolderContextOrOpts =
  | { id: string; name: string }
  | { redirectOnDenied?: boolean; folderContext?: WorkspaceFolderRef }
  | null;

export interface CreateAndOpenCanvasOpts {
  title?: string;
  spaceType?: SpaceType;
  folderId?: string | null;
  folderName?: string | null;
  seedStarterNode?: boolean;
}

function resolveInitialView(): { view: AppView; sharedId: string } {
  if (typeof window === 'undefined') {
    return { view: 'home', sharedId: '' };
  }
  const hash = window.location.hash;
  if (hash.startsWith('#share/')) {
    return { view: 'shared', sharedId: hash.slice('#share/'.length).split('?')[0] };
  }
  if (hash.startsWith('#canvas')) return { view: 'canvas', sharedId: '' };
  if (hash === '#workspace') return { view: 'workspace', sharedId: '' };
  if (
    hash === '#/audit' ||
    hash.startsWith('#/audit?') ||
    hash === '#audit' ||
    hash.startsWith('#audit?')
  ) {
    return { view: 'audit', sharedId: '' };
  }
  if (
    hash === '#/admin/evals' ||
    hash.startsWith('#/admin/evals?') ||
    hash === '#admin/evals' ||
    hash.startsWith('#admin/evals?')
  ) {
    return { view: 'admin_evals', sharedId: '' };
  }
  if (hash === '#login' || hash === '#register') return { view: 'auth', sharedId: '' };
  return { view: 'home', sharedId: '' };
}

const navCounters = getOrCreateDevSingleton('useNavigationStore:counters', () => ({
  navigationSeq: 0,
  sessionGeneration: 0,
}));

export function getNavigationSeq(): number {
  return navCounters.navigationSeq;
}

export function bumpNavigationSeq(): number {
  navCounters.navigationSeq += 1;
  return navCounters.navigationSeq;
}

export function getSessionGeneration(): number {
  return navCounters.sessionGeneration;
}

export function bumpSessionGeneration(): number {
  clearWorkspaceHistory();
  navCounters.sessionGeneration += 1;
  return navCounters.sessionGeneration;
}

export interface NavigationStoreState {
  currentView: AppView;
  sharedCanvasId: string;
  restoreWorkspace: boolean;
  workspaceSpace: SpaceType;
  workspaceFolder: WorkspaceFolderRef;
  workspaceFolderCanEdit: boolean;
  openingCanvasId: string | null;
  activeCanvasId: string;

  enterAuth: (mode?: 'login' | 'register') => void;
  enterWorkspace: (opts?: { space?: SpaceType; folder?: WorkspaceFolderRef }) => void;
  enterAudit: () => void;
  enterAdminEvals: (query?: string) => void;
  enterSharedCanvas: (canvasId: string) => void;
  goHome: () => void;
  setWorkspaceSpace: (space: SpaceType) => void;
  setWorkspaceFolder: (folder: WorkspaceFolderRef) => void;
  setWorkspaceFolderCanEdit: (canEdit: boolean) => void;
  setOpeningCanvasId: (id: string | null) => void;
  setActiveCanvasId: (id: string) => void;
  commitCanvasOpened: (canvasId: string) => void;
  syncRenamedWorkspaceFolder: (folderId: string, newName: string) => void;
  cleanupDeletedWorkspaceFolder: (folderId: string) => void;

  openCanvasInWorkspace: (
    canvasId: string,
    folderContextOrOpts?: OpenCanvasFolderContextOrOpts,
    opts?: { redirectOnDenied?: boolean },
  ) => Promise<void>;
  createAndOpenCanvas: (opts?: CreateAndOpenCanvasOpts) => Promise<CanvasSummary | null>;
  applyCanvasDeepLinkParams: (rawQuery: string) => void;
  resetCanvasSession: (opts?: { preserveView?: boolean }) => void;
}

const initialRoute = resolveInitialView();

async function loadCanvasStoreActions(): Promise<{
  openCanvasInWorkspace: NavigationStoreState['openCanvasInWorkspace'];
  createAndOpenCanvas: (opts?: CreateAndOpenCanvasOpts) => Promise<CanvasSummary>;
}> {
  const loaded = getCanvasStoreState();
  if (loaded) {
    void preloadCanvasStudioChunks().catch(() => null);
    return {
      openCanvasInWorkspace: loaded.openCanvasInWorkspace,
      createAndOpenCanvas: loaded.createAndOpenCanvas,
    };
  }
  const [{ useCanvasStore }] = await Promise.all([
    import('@/store/useCanvasStore'),
    preloadCanvasStudioChunks().catch(() => null),
  ]);
  const state = useCanvasStore.getState();
  return {
    openCanvasInWorkspace: state.openCanvasInWorkspace,
    createAndOpenCanvas: state.createAndOpenCanvas,
  };
}

export const useNavigationStore: UseBoundStore<StoreApi<NavigationStoreState>> =
  getOrCreateDevSingleton('useNavigationStore', () =>
    create<NavigationStoreState>()((set, get) => ({
  currentView: initialRoute.view,
  restoreWorkspace: initialRoute.view === 'workspace',
  sharedCanvasId: initialRoute.sharedId,
  workspaceSpace: 'personal',
  workspaceFolder: null,
  workspaceFolderCanEdit: true,
  openingCanvasId: null,
  activeCanvasId: '',

  enterAuth: (mode = 'login') => {
    bumpNavigationSeq();
    set({
      openingCanvasId: null,
      currentView: 'auth',
    });
    if (typeof window === 'undefined') return;
    const targetHash = mode === 'register' ? '#register' : '#login';
    if (window.location.hash !== targetHash) {
      window.history.pushState(null, '', targetHash);
    }
  },

  enterWorkspace: (opts) => {
    bumpNavigationSeq();
    const resume = navigateWorkspace(opts?.space, opts && 'folder' in opts ? opts.folder?.id ?? null : undefined);
    set((state) => ({
      openingCanvasId: null,
      currentView: 'workspace',
      restoreWorkspace: (!opts && state.restoreWorkspace) || (resume && state.currentView !== 'workspace'),
      workspaceSpace: opts?.space ?? state.workspaceSpace,
      workspaceFolder: opts && 'folder' in opts ? (opts.folder ?? null) : state.workspaceFolder,
      workspaceFolderCanEdit:
        opts && 'folder' in opts ? true : state.workspaceFolderCanEdit,
    }));
    // WorkspacePage shares its cancellable folder read with the memory store.
    getCanvasStoreState()?.syncActiveFolderMemoriesView();
  },

  enterAudit: () => {
    bumpNavigationSeq();
    set({
      openingCanvasId: null,
      currentView: 'audit',
    });
    if (typeof window === 'undefined') return;
    const curHash = window.location.hash;
    if (curHash === '#audit' || curHash.startsWith('#audit?')) {
      const query = curHash.slice('#audit'.length);
      window.history.replaceState(null, '', `#/audit${query}`);
    } else if (curHash !== '#/audit' && !curHash.startsWith('#/audit?')) {
      window.history.pushState(null, '', '#/audit');
    }
  },

  enterAdminEvals: (query) => {
    bumpNavigationSeq();
    set({
      openingCanvasId: null,
      currentView: 'admin_evals',
    });
    if (typeof window === 'undefined') return;
    const curHash = window.location.hash;
    const wasAdminEvals =
      curHash === '#/admin/evals' ||
      curHash.startsWith('#/admin/evals?') ||
      curHash === '#admin/evals' ||
      curHash.startsWith('#admin/evals?');
    if (query !== undefined) {
      let suffix = query.trim();
      if (suffix.startsWith('#/admin/evals')) {
        suffix = suffix.slice('#/admin/evals'.length);
      } else if (suffix.startsWith('#admin/evals')) {
        suffix = suffix.slice('#admin/evals'.length);
      }
      if (suffix && !suffix.startsWith('?')) {
        suffix = `?${suffix}`;
      }
      const targetHash = `#/admin/evals${suffix}`;
      if (curHash !== targetHash) {
        if (wasAdminEvals) {
          window.history.replaceState(null, '', targetHash);
        } else {
          window.history.pushState(null, '', targetHash);
        }
      }
      window.dispatchEvent(new CustomEvent('lumen:admin-evals-nav'));
      return;
    }
    if (curHash === '#admin/evals' || curHash.startsWith('#admin/evals?')) {
      const q = curHash.slice('#admin/evals'.length);
      window.history.replaceState(null, '', `#/admin/evals${q}`);
    } else if (curHash !== '#/admin/evals' && !curHash.startsWith('#/admin/evals?')) {
      window.history.pushState(null, '', '#/admin/evals');
    }
  },

  enterSharedCanvas: (canvasId) => {
    bumpNavigationSeq();
    set({
      openingCanvasId: null,
      sharedCanvasId: canvasId,
      currentView: 'shared',
    });
    if (typeof window === 'undefined') return;
    const targetHash = `#share/${canvasId}`;
    if (window.location.hash !== targetHash) {
      window.history.pushState(null, '', targetHash);
    }
  },

  goHome: () => {
    bumpNavigationSeq();
    set({
      openingCanvasId: null,
      currentView: 'home',
    });
    if (typeof window !== 'undefined' && window.location.hash !== '') {
      window.history.pushState(
        null,
        '',
        window.location.pathname + window.location.search,
      );
    }
  },

  setWorkspaceSpace: (space) => {
    set({
      workspaceSpace: space,
      workspaceFolder: null,
      workspaceFolderCanEdit: true,
    });
    getCanvasStoreState()?.syncActiveFolderMemoriesView();
  },

  setWorkspaceFolder: (folder) => {
    set({
      workspaceFolder: folder,
      workspaceFolderCanEdit: true,
    });
    // WorkspacePage shares its cancellable folder read with the memory store.
    getCanvasStoreState()?.syncActiveFolderMemoriesView();
  },

  setWorkspaceFolderCanEdit: (canEdit) => {
    set({ workspaceFolderCanEdit: canEdit });
  },

  setOpeningCanvasId: (id) => {
    set({ openingCanvasId: id });
  },

  setActiveCanvasId: (id) => {
    set({ activeCanvasId: id });
  },

  commitCanvasOpened: (canvasId) => {
    set({
      currentView: 'canvas',
      openingCanvasId: null,
      activeCanvasId: canvasId,
    });
  },

  syncRenamedWorkspaceFolder: (folderId, newName) => {
    const clean = newName.trim();
    if (!folderId || !clean) return;
    set((state) =>
      state.workspaceFolder?.id === folderId
        ? { workspaceFolder: { id: folderId, name: clean } }
        : state,
    );
  },

  cleanupDeletedWorkspaceFolder: (folderId) => {
    if (!folderId) return;
    set((state) =>
      state.workspaceFolder?.id === folderId
        ? { workspaceFolder: null, workspaceFolderCanEdit: true }
        : state,
    );
  },

  openCanvasInWorkspace: async (canvasId, folderContextOrOpts, opts) => {
    const qIdx = canvasId.indexOf('?');
    const cleanId = qIdx >= 0 ? canvasId.slice(0, qIdx) : canvasId;
    if (!cleanId) return;
    const preSeq = bumpNavigationSeq();
    const preGen = getSessionGeneration();
    set({ openingCanvasId: cleanId });
    try {
      const actions = await loadCanvasStoreActions();
      if (
        getNavigationSeq() !== preSeq ||
        getSessionGeneration() !== preGen ||
        get().openingCanvasId !== cleanId
      ) {
        if (get().openingCanvasId === cleanId) {
          set({ openingCanvasId: null });
        }
        return;
      }
      await actions.openCanvasInWorkspace(canvasId, folderContextOrOpts, opts);
    } catch (err) {
      if (get().openingCanvasId === cleanId) {
        set({ openingCanvasId: null });
      }
      throw err;
    }
  },

  createAndOpenCanvas: async (opts): Promise<CanvasSummary | null> => {
    const preSeq = bumpNavigationSeq();
    const preGen = getSessionGeneration();
    set({ openingCanvasId: null });
    const actions = await loadCanvasStoreActions();
    if (getNavigationSeq() !== preSeq || getSessionGeneration() !== preGen) {
      return null;
    }
    return actions.createAndOpenCanvas(opts);
  },

  applyCanvasDeepLinkParams: (rawQuery) => {
    getCanvasStoreState()?.applyCanvasDeepLinkParams(rawQuery);
  },

  resetCanvasSession: (opts) => {
    bumpSessionGeneration();
    bumpNavigationSeq();
    set((state) => ({
      currentView: opts?.preserveView ? state.currentView : 'home',
      sharedCanvasId: '',
      restoreWorkspace: false,
      workspaceSpace: 'personal',
      workspaceFolder: null,
      workspaceFolderCanEdit: true,
      openingCanvasId: null,
      activeCanvasId: '',
    }));
    getCanvasStoreState()?.resetCanvasStateOnly();
  },
})),
  );
