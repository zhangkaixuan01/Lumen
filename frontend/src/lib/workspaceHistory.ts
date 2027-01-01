import type { CanvasSort } from '@/api/workspace';
import type { SpaceType } from '@/types/canvas';

export interface WorkspaceResult {
  user: string;
  team: string | null;
  folder?: string;
  search: string;
  kind: 'all' | 'folders' | 'canvases';
  sort: CanvasSort;
  view: 'grid' | 'list';
  loaded: number;
  top: number;
  anchor?: string;
  offset?: number;
  openedCanvasId?: string;
}

// Only an opaque pointer enters browser history. Never put a search, title or
// selection in a URL, persisted history state or another account's session.
const entries = new Map<string, WorkspaceResult>();
let sequence = 0;
const prefix = Math.random().toString(36).slice(2);
const newKey = () => prefix + '-' + ++sequence;
export const clearWorkspaceHistory = () => entries.clear();

export function resultForEntry(user?: string) {
  if (!user || typeof window === 'undefined' || window.location.hash !== '#workspace') return;
  const result = entries.get(window.history.state?.workspaceEntry);
  return result?.user === user ? result : undefined;
}

export function rememberResult(result: WorkspaceResult) {
  if (window.location.hash !== '#workspace') return;
  let key = window.history.state?.workspaceEntry;
  if (!entries.has(key)) {
    key = newKey();
    window.history.replaceState({ ...window.history.state, workspaceEntry: key }, '');
  }
  entries.set(key, result);
  if (entries.size > 40) entries.delete(entries.keys().next().value!);
}

export function canvasHistoryState(openedCanvasId?: string) {
  const entry = window.history.state?.workspaceEntry;
  const result = entries.get(entry);
  if (window.location.hash !== '#workspace' || !result) return null;
  result.openedCanvasId = openedCanvasId;
  return { fromWorkspace: entry };
}

// Browser Back already points to the original entry. An in-app return gets a
// new entry so subsequent edits never overwrite the original result.
export function navigateWorkspace(space?: SpaceType, folder?: string | null) {
  if (typeof window === 'undefined') return false;
  if (window.location.hash === '#workspace') return entries.has(window.history.state?.workspaceEntry);
  const origin = entries.get(window.history.state?.fromWorkspace);
  const resume = origin && (!space || (space === 'team') === Boolean(origin.team))
    && (folder === undefined || folder === (origin.folder ?? null));
  window.history.pushState(null, '', '#workspace');
  if (resume) rememberResult({ ...origin });
  return !!resume;
}
