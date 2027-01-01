// @vitest-environment jsdom
import { act, createElement } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import * as api from '@/lib/api';
import type { FolderItem } from '@/types/canvas';
import { canTransferCanvas } from '@/lib/canvasTransfer';
import { runBatchDelete } from '@/components/workspace/batchDelete';
import { useFolderMove } from '@/components/workspace/useFolderMove';
import { permissionResultToast } from '@/lib/permissionResultToast';

let root: Root;
beforeEach(() => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  root = createRoot(document.createElement('div'));
});
afterEach(() => {
  act(() => root.unmount());
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

it('only permits the creator to move a team canvas to personal space, including mixed selections', () => {
  const allowed = (id: string | null) => canTransferCanvas('team', id, 'admin');
  expect(['admin', 'member'].every(allowed)).toBe(false);
  expect(['admin'].every(allowed)).toBe(true);
  expect(allowed('member')).toBe(false);
  expect(allowed(null)).toBe(false);
  expect(canTransferCanvas('personal', null, 'admin')).toBe(true);
});

it.each([0, 1, 2])('distinguishes partial moves and counts acknowledged deletions (%d/2)', async (affected) => {
  vi.stubGlobal('fetch', vi.fn(async () => Response.json({ affected })));
  const ids = ['a', 'b'];
  const move = api.batchCanvasesApi({ canvas_ids: ids, action: 'move_to_folder', target_folder_id: 'project' });
  if (affected === 2) await expect(move).resolves.toMatchObject({ affected });
  else await expect(move).rejects.toMatchObject({ affected, expected: 2 });
  const result = await runBatchDelete({ canvasIds: ids, folderIds: ['folder'] }, {
    deleteCanvases: (canvas_ids) => api.batchCanvasesApi({ canvas_ids, action: 'delete' }),
    deleteFolder: vi.fn(), onProgress: vi.fn(), signal: new AbortController().signal,
  });
  expect(result).toMatchObject({ finished: 3, deleted: affected + 1, failedCanvases: 2 - affected, skipped: 0 });
});

it('caps project delete concurrency and stops queued projects and canvases, retaining failures for retry', async () => {
  const abort = new AbortController();
  const wait = Promise.withResolvers<void>();
  const remove = vi.fn(async (id: string) => {
    await wait.promise;
    if (id === 'f1') throw Error('denied');
  });
  const removeCanvases = vi.fn();
  const plan = { folderIds: Array.from({ length: 80 }, (_, i) => 'f' + i), canvasIds: ['canvas'] };
  const task = runBatchDelete(plan, {
    signal: abort.signal, deleteFolder: remove, deleteCanvases: removeCanvases, onProgress: vi.fn(),
  });
  expect(remove).toHaveBeenCalledTimes(4);
  abort.abort();
  wait.resolve();
  const result = await task;
  expect(removeCanvases).not.toHaveBeenCalled();
  expect(remove).toHaveBeenCalledTimes(4);
  expect(result).toMatchObject({ finished: 4, deleted: 3, skipped: 77, failedFolders: [{ id: 'f1', message: 'denied' }] });
  const retry = vi.fn();
  const retried = await runBatchDelete({ folderIds: result.failedFolders.map((f) => f.id), canvasIds: [] }, {
    signal: new AbortController().signal, deleteFolder: retry, deleteCanvases: removeCanvases, onProgress: vi.fn(),
  });
  expect(retry).toHaveBeenCalledWith('f1');
  expect(retried.deleted).toBe(1);
});

it('cancels late folder menus and stale dialog actions on team changes and rapid reopening', async () => {
  let current!: ReturnType<typeof useFolderMove>;
  function Probe({ team }: { team: string }) {
    current = useFolderMove({
      scope: team, teamId: team, space: 'team', onCreated: vi.fn(), onMoved: vi.fn(), reload: vi.fn(),
    });
    return null;
  }
  const old = Promise.withResolvers<FolderItem[]>();
  const superseded = Promise.withResolvers<FolderItem[]>();
  const folders = vi.spyOn(api, 'fetchFolders').mockReturnValueOnce(old.promise)
    .mockReturnValueOnce(superseded.promise).mockResolvedValueOnce([{ id: 'right' } as FolderItem]);
  const move = vi.spyOn(api, 'batchCanvasesApi').mockResolvedValue({ affected: 1 });
  const create = vi.spyOn(api, 'createFolderApi');
  act(() => root.render(createElement(Probe, { team: 'A' })));
  act(() => { void current.open(['a']); });
  act(() => root.render(createElement(Probe, { team: 'B' })));
  expect(folders.mock.calls[0][2]?.aborted).toBe(true);
  await act(async () => { old.resolve([]); });
  expect(current.moveModal).toBeNull();
  act(() => { void current.open(['ignored']); });
  await act(async () => { await current.open(['b']); });
  await act(async () => { superseded.resolve([]); });
  expect(current.moveModal?.canvasIds).toEqual(['b']);
  expect(current.allSpaceFolders[0].id).toBe('right');
  act(() => current.setNewFolderInlineName('draft'));
  const stale = current;
  act(() => root.render(createElement(Probe, { team: 'A' })));
  await stale.handleConfirmMoveToFolder('right');
  await stale.handleCreateFolderInsideMoveModal();
  expect(create).not.toHaveBeenCalled();
  expect(move).not.toHaveBeenCalled();
  expect(current.moveModal).toBeNull();
});

it('reads the server resolution and old scope field, refuses unknown statuses, and explains conflicting clicks', async () => {
  vi.stubGlobal('fetch', vi.fn()
    .mockResolvedValueOnce(Response.json({ status: 'approved', resolved_scope: 'folder' }))
    .mockResolvedValueOnce(Response.json({ status: 'rejected', grant_scope: null }))
    .mockResolvedValueOnce(Response.json({})));
  const approved = await api.resolveEditRequestApi('req', { action: 'reject' });
  expect(approved.grant_scope).toBe('folder');
  expect(permissionResultToast(approved, 'reject').message).toContain('已授权编辑整个项目');
  const rejected = await api.resolveEditRequestApi('req', { action: 'approve', grant_scope: 'folder' });
  expect(rejected.grant_scope).toBeNull();
  expect(permissionResultToast(rejected, 'approve').message).toContain('已拒绝');
  await expect(api.resolveEditRequestApi('req', { action: 'approve' })).rejects.toThrow('无法确认');
});

it('identifies only unacknowledged IDs, never guessing from order or malformed receipts', async () => {
  const perform = async (receipt: object) => {
    vi.stubGlobal('fetch', vi.fn(async () => Response.json(receipt)));
    return runBatchDelete({ canvasIds: ['a', 'b', 'c'], folderIds: [] }, {
      signal: new AbortController().signal, deleteFolder: vi.fn(), onProgress: vi.fn(),
      deleteCanvases: (canvas_ids) => api.batchCanvasesApi({ canvas_ids, action: 'delete' }),
    });
  };
  expect(await perform({ affected: 2, deleted_ids: ['c', 'a'] })).toMatchObject({ deleted: 2, unconfirmedIds: ['b'] });
  expect((await perform({ affected: 2 })).unconfirmedIds).toBeUndefined();
  for (const ids of [null, 'a,b,c', { a: 1, b: 1, c: 1 }]) {
    expect(await perform({ affected: 3, deleted_ids: ids })).toMatchObject({ deleted: 0, failedCanvases: 3 });
  }
  for (const ids of [['a', 'a'], ['d', 'a'], ['c']]) {
    expect(await perform({ affected: 2, deleted_ids: ids })).toMatchObject({ deleted: 0, failedCanvases: 3 });
  }
});
