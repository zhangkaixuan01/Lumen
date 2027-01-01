import { getAuthState } from './authAccess';

// Drafts live in one tab only. Files and signed media URLs must never be serialized.
const prefix = 'lumen.tab.v1:';
const maxAge = 12 * 60 * 60 * 1000;
const fallback = new Map<string, string>();

// Only a guest who has actually entered authentication opts into tab recovery.
export const guestHomeKey = prefix + 'guest-home';
export interface GuestDraft {
  prompt: string;
  fileNames: string[];
  importOnly: boolean;
  generationMode?: 'manual' | 'auto' | 'smart';
}

export function saveGuestDraft(draft: GuestDraft, queued: boolean) {
  const { prompt, fileNames, importOnly, generationMode } = draft;
  if (!prompt.trim() && !fileNames.length) {
    clearHomeDraft(guestHomeKey);
    return;
  }
  saveDraft(guestHomeKey, { prompt, fileNames, importOnly, generationMode, queued });
}

export function readGuestDraft(queuedOnly = false): GuestDraft | null {
  const data = readDraft<GuestDraft & { queued: boolean }>(guestHomeKey);
  if (!data || (queuedOnly && data.queued !== true) || typeof data.prompt !== 'string' ||
      !Array.isArray(data.fileNames) || !data.fileNames.every(name => typeof name === 'string') ||
      (!data.prompt.trim() && !data.fileNames.length)) return null;
  const mode = data.generationMode;
  return {
    prompt: data.prompt, fileNames: data.fileNames, importOnly: data.importOnly === true,
    generationMode: mode === 'smart' || mode === 'manual' || mode === 'auto' ? mode : undefined,
  };
}

export function draftKey(kind: 'home' | 'composer' | 'markup' | 'approval' | 'sound', canvas = '', id = '') {
  const user = getAuthState()?.user?.id;
  return user && (kind === 'home' || (canvas && id))
    ? prefix + [user, canvas, kind, id].map(encodeURIComponent).join(':') : '';
}

export function dropDraft(key: string) {
  if (!key) return;
  fallback.delete(key);
  try { sessionStorage.removeItem(key); } catch { /* private browsing */ }
}

export function saveDraft(key: string, value: unknown) {
  if (!key) return false;
  const record = JSON.stringify({ at: Date.now(), value });
  try {
    sessionStorage.setItem(key, record);
    fallback.delete(key);
    return true;
  } catch {
    dropDraft(key);
    fallback.set(key, record);
    return false;
  }
}

function readRecord<T>(key: string): { at: number; value: T } | null {
  if (!key) return null;
  try {
    const raw = fallback.get(key) ?? sessionStorage.getItem(key);
    if (!raw) return null;
    const record = JSON.parse(raw);
    const age = Date.now() - record?.at;
    if (Number.isFinite(record?.at) && age >= 0 && age < maxAge) return record;
  } catch { /* unreadable or expired */ }
  dropDraft(key);
  if (homeFiles?.key === key) homeFiles = null;
  return null;
}

export function readDraft<T>(key: string): T | null {
  return readRecord<T>(key)?.value ?? null;
}

// A reload or initial password change must not renew an automatic action.
export function guestIntentDeadline() {
  return (readRecord(guestHomeKey)?.at ?? Date.now()) + maxAge;
}

export function pruneExpiredDrafts() {
  try {
    for (let i = sessionStorage.length - 1; i >= 0; i--) {
      const key = sessionStorage.key(i);
      if (key?.startsWith(prefix)) readDraft(key);
    }
  } catch { /* no session storage */ }
}

export function clearTabDrafts(canvas?: string) {
  const user = getAuthState()?.user?.id;
  const start = canvas ? prefix + encodeURIComponent(user ?? '') + ':' + encodeURIComponent(canvas) + ':' : prefix;
  for (const key of fallback.keys()) if (key.startsWith(start)) fallback.delete(key);
  try {
    for (let i = sessionStorage.length - 1; i >= 0; i--) {
      const key = sessionStorage.key(i);
      if (key?.startsWith(start)) dropDraft(key);
    }
  } catch { /* no session storage */ }
  if (!canvas) homeFiles = null;
}

// Duplicate file names represent separate attachments. Consume only validated files.
export function remainingAttachmentNames(names: string[], files: File[]) {
  const rest = [...names];
  for (const file of files) {
    const index = rest.indexOf(file.name);
    if (index >= 0) rest.splice(index, 1);
  }
  return rest;
}

let homeFiles: { key: string; files: File[] } | null = null;
export function setHomeFiles(key: string, files: File[]) {
  homeFiles = key && files.length ? { key, files } : null;
}
export function getHomeFiles(key: string) {
  return homeFiles?.key === key ? homeFiles.files : [];
}
export function clearHomeDraft(key: string) {
  dropDraft(key);
  if (homeFiles?.key === key) homeFiles = null;
}
