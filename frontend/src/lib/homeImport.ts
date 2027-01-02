import { importReceipt, uploadAssetApi } from '@/api/library';
import { getSessionGeneration, useNavigationStore } from '@/store/useNavigationStore';
import { useCanvasStore } from '@/store/useCanvasStore';
import { draftKey, dropDraft, readDraft, saveDraft } from '@/store/tabDrafts';
import { localeText } from '@/lib/localeText';
import { usePreferencesStore } from '@/store/usePreferencesStore';

type ImportItem = {
  id: string;
  asset?: string;
  attempted?: boolean;
  saved?: boolean;
};

export type HomeImport = {
  canvas: string;
  thread: string;
  importOnly: boolean;
  intent: string;
  items: ImportItem[];
  sending?: boolean;
};

const key = () => draftKey('home', 'personal', 'import');
const copy = (cn: string, tw: string, en: string) => localeText(usePreferencesStore.getState().locale, cn, tw, en);
const failed = () => new Error(copy('原画布或素材已变化，请核对后重新开始', '原畫布或素材已變更，請確認後重新開始', 'The canvas or files changed. Check them before starting again.'));
export const importNode = (item: ImportItem) => 'nod_' + item.id;
export const forgetImport = () => dropDraft(key());
export function currentImport() {
  const batch = readDraft<HomeImport>(key());
  if (!batch || typeof batch.canvas !== 'string' || !batch.canvas || typeof batch.thread !== 'string' ||
      typeof batch.importOnly !== 'boolean' || typeof batch.intent !== 'string' ||
      !Array.isArray(batch.items) || !batch.items.length || batch.items.length > 6 ||
      !batch.items.every(i => /^[0-9a-f]{32}$/.test(i?.id)) ||
      new Set(batch.items.map(i => i.id)).size !== batch.items.length) return null;
  return batch;
}

const hex = (bytes: Uint8Array) => Array.from(bytes, n => n.toString(16).padStart(2, '0')).join('');
const newId = () => hex(crypto.getRandomValues(new Uint8Array(16)));
const hash = async (data: ArrayBuffer) => hex(new Uint8Array(await crypto.subtle.digest('SHA-256', data)));
const ephemeral = new WeakMap<object, string>();
const localIntents = new WeakMap<File, { signature: string; id: string }>();
function memoryId(value: object) {
  if (!ephemeral.has(value)) ephemeral.set(value, newId());
  return ephemeral.get(value)!;
}

// Keep file bytes, names, URLs, and prompt contents out of the receipt. Hash
// bounded chunks sequentially so a large upload doesn't need a second full copy.
async function fingerprint(intent: string, files: File[]) {
  const parts = [intent];
  for (const file of files) {
    parts.push(file.name, file.type, String(file.size));
    if (!crypto.subtle) {
      parts.push(memoryId(file));
      continue;
    }
    const chunk = 4 * 1024 * 1024;
    for (let start = 0; start < file.size; start += chunk) {
      parts.push(await hash(await file.slice(start, start + chunk).arrayBuffer()));
    }
  }
  if (crypto.subtle) return hash(new TextEncoder().encode(JSON.stringify(parts)).buffer);
  // On insecure origins an in-memory identity is valid only until a reload.
  const signature = JSON.stringify(parts);
  const known = localIntents.get(files[0]);
  if (known?.signature === signature) return known.id;
  const id = newId();
  localIntents.set(files[0], { signature, id });
  return id;
}

export async function prepareImport(files: File[], importOnly: boolean, draft: unknown) {
  const existing = currentImport();
  if (!files.length && !existing) return null;
  if (existing?.sending) throw new Error(copy('提交结果待核对，请查看原画布', '提交結果待確認，請查看原畫布', 'Check submission status on the original canvas.'));
  if (!files.length) throw failed();
  const intent = await fingerprint(JSON.stringify([importOnly, draft]), files);
  if (existing && (existing.intent !== intent || existing.items.length !== files.length)) {
    throw new Error(copy('请按原顺序添加原文件并保留原稿，或结束上次导入', '請按原順序加入原檔並保留原稿，或結束上次匯入', 'Restore the original draft and files in order or end the previous import.'));
  }
  const batch: HomeImport = existing ?? {
    canvas: '', thread: '', importOnly, intent, items: files.map(() => ({ id: newId() })),
  };
  return batch;
}

export function saveImport(batch: HomeImport) {
  if (batch.canvas && key()) saveDraft(key(), batch);
}

export function verifyReference(item: ImportItem) {
  const node = useCanvasStore.getState().nodes.find(n => n.id === importNode(item));
  if (!node && !item.saved) return false;
  const output = node?.type === 'mediaNode' ? node.data.output : null;
  if (!node || node.hidden || !item.asset || output?.asset_id !== item.asset ||
      Number(output.active_version ?? 1) !== 1) throw failed();
  return true;
}

export async function openImport(batch: HomeImport) {
  const session = getSessionGeneration();
  await useCanvasStore.getState().openCanvasInWorkspace(batch.canvas, { redirectOnDenied: false });
  const state = useCanvasStore.getState();
  if (session !== getSessionGeneration() || useNavigationStore.getState().currentView !== 'canvas' ||
      state.activeCanvasId !== batch.canvas || state.activeSpaceType !== 'personal' ||
      !state.canEditActiveCanvas || (batch.thread && !state.threads.some(t => t.id === batch.thread))) throw failed();
  batch.items.forEach(verifyReference);
  return { id: batch.canvas, space_type: 'personal' as const, threads: [{ id: batch.thread }] };
}

export async function recoverAsset(batch: HomeImport, item: ImportItem, file: File, current: () => boolean) {
  // A missing response is not proof that the upload failed.
  const prior = item.attempted ? await importReceipt(item.id) : null;
  if (!current() || (item.asset && item.asset !== prior?.id)) throw failed();
  item.attempted = true;
  saveImport(batch);
  const asset = prior ?? await uploadAssetApi(file, { spaceType: 'personal', importId: item.id, current });
  if (!current()) throw failed();
  item.asset = asset.id;
  saveImport(batch);
  return asset;
}
