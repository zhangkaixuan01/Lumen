import { useLayoutEffect, useRef, useState } from 'react';
import { batchCanvasesApi, createFolderApi, fetchFolders, PartialCanvasMoveError } from '@/lib/api';
import { useI18n } from '@/lib/i18n';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import type { FolderItem, SpaceType } from '@/types/canvas';

export function useFolderMove(options: {
  scope: string;
  space: SpaceType;
  teamId: string | null;
  onCreated: (folder: FolderItem) => void;
  onMoved: () => void;
  reload: () => Promise<void>;
}) {
  const { scope, space, teamId, onCreated, onMoved, reload } = options;
  const { t } = useI18n();
  const showToast = useRuntimeStore((s) => s.showToast);
  const active = useRef<AbortController | null>(null);
  const [modal, setModal] = useState<{ canvasIds: string[]; scope: string; signal: AbortSignal } | null>(null);
  const [allSpaceFolders, setAllSpaceFolders] = useState<FolderItem[]>([]);
  const [newFolderInlineName, setNewFolderInlineName] = useState('');
  const [movingSubmitting, setMovingSubmitting] = useState(false);
  const [creatingInlineFolder, setCreatingInlineFolder] = useState(false);
  const moveModal = modal?.scope === scope ? modal : null;
  const close = () => {
    active.current?.abort();
    active.current = null;
    setModal(null);
    setMovingSubmitting(false);
    setCreatingInlineFolder(false);
    setAllSpaceFolders([]);
    setNewFolderInlineName('');
  };

  useLayoutEffect(() => {
    close();
    return () => active.current?.abort();
  }, [scope]);

  const open = async (canvasIds: string[]) => {
    if (!canvasIds.length || movingSubmitting || creatingInlineFolder) return;
    close();
    active.current = new AbortController();
    const { signal } = active.current;
    try {
      const list = await fetchFolders(space, teamId, signal);
      if (signal.aborted) return;
      setAllSpaceFolders(list);
      setModal({ canvasIds, scope, signal });
    } catch (err) {
      if (!signal.aborted) showToast(
        err instanceof Error ? err.message : t.workspace.toastFoldersLoadFailed, 'warning',
      );
    }
  };

  const handleConfirmMoveToFolder = async (targetFolderId: string | null) => {
    if (!moveModal || moveModal.signal.aborted || movingSubmitting || creatingInlineFolder) return;
    setMovingSubmitting(true);
    try {
      await batchCanvasesApi({
        canvas_ids: moveModal.canvasIds,
        action: 'move_to_folder',
        target_folder_id: targetFolderId,
      });
      if (moveModal.signal.aborted) return;
      close();
      onMoved();
      showToast(targetFolderId ? t.workspace.toastMovedToFolder : t.workspace.toastMovedToRoot, 'success');
      await reload();
    } catch (err) {
      if (moveModal.signal.aborted) return;
      showToast(err instanceof Error ? err.message : t.workspace.toastMoveFailed, 'warning');
      if (err instanceof PartialCanvasMoveError) {
        close();
        onMoved();
        await reload();
      }
    } finally {
      if (!moveModal.signal.aborted) setMovingSubmitting(false);
    }
  };

  const handleCreateFolderInsideMoveModal = async () => {
    const name = newFolderInlineName.trim();
    if (!moveModal || moveModal.signal.aborted || !name || creatingInlineFolder || movingSubmitting) return;
    setCreatingInlineFolder(true);
    try {
      const created = await createFolderApi(name, space, teamId);
      if (moveModal.signal.aborted) return;
      setAllSpaceFolders((prev) => [created, ...prev]);
      onCreated(created);
      setNewFolderInlineName('');
    } catch (err) {
      if (!moveModal.signal.aborted) showToast(
        err instanceof Error ? err.message : t.workspace.toastFolderCreateFailed, 'warning',
      );
    } finally {
      if (!moveModal.signal.aborted) setCreatingInlineFolder(false);
    }
  };

  return {
    moveModal, allSpaceFolders, newFolderInlineName, setNewFolderInlineName,
    movingSubmitting, creatingInlineFolder, open, close,
    handleConfirmMoveToFolder, handleCreateFolderInsideMoveModal,
  };
}
