import { useEffect, useId, useState } from 'react';
import { FileEdit, FolderOpen, Lock, Send } from 'lucide-react';
import { create } from 'zustand';
import { Button, Dialog, Input } from '@/components/ui';
import { requestEditPermissionApi } from '@/lib/api';
import { LAYERS } from '@/lib/layers';
import { getCanvasStoreState } from '@/store/canvasStoreRegistry';
import { useRuntimeStore } from '@/store/useRuntimeStore';

export interface RequestEditModalParams {
  resourceType: 'canvas' | 'folder';
  resourceId: string;
  resourceTitle?: string;
  folderId?: string | null;
  folderName?: string | null;
  ownerName?: string | null;
  onSuccess?: (result: {
    requestId: string;
    scope: 'canvas' | 'folder';
    alreadyCanEdit?: boolean;
  }) => void;
}

interface RequestEditModalStoreState {
  target: RequestEditModalParams | null;
  openRequestEditModal: (params: RequestEditModalParams) => void;
  closeRequestEditModal: () => void;
}

export const useRequestEditModalStore = create<RequestEditModalStoreState>()((set) => ({
  target: null,
  openRequestEditModal: (params) => set({ target: params }),
  closeRequestEditModal: () => set({ target: null }),
}));

export function RequestEditPermissionModal() {
  const target = useRequestEditModalStore((s) => s.target);
  const closeModal = useRequestEditModalStore((s) => s.closeRequestEditModal);

  const [scope, setScope] = useState<'canvas' | 'folder'>('canvas');
  const [note, setNote] = useState('');
  const [submitting, setSubmitting] = useState(false);
  const [errorText, setErrorText] = useState<string | null>(null);
  const noteInputId = useId();

  const canChooseProjectScope =
    target?.resourceType === 'canvas' && Boolean(target.folderId);

  useEffect(() => {
    if (!target) return;
    setScope(target.resourceType === 'folder' ? 'folder' : 'canvas');
    setNote('');
    setSubmitting(false);
    setErrorText(null);
  }, [target]);

  const effectiveScope: 'canvas' | 'folder' =
    target?.resourceType === 'folder'
      ? 'folder'
      : canChooseProjectScope
        ? scope
        : 'canvas';
  const effectiveResourceId =
    effectiveScope === 'folder' && target?.folderId
      ? target.folderId
      : (target?.resourceId ?? '');
  const folderDisplayName = target?.folderName || '所属项目';
  const ownerDisplay = target?.ownerName ? `@${target.ownerName.replace(/^@/, '')}` : '作者';

  const unlockActivePermissionsIfMatched = () => {
    if (!target) return;
    const canvasState = getCanvasStoreState();
    if (!canvasState) return;
    const affectsActiveCanvas =
      (target.resourceType === 'canvas' && canvasState.activeCanvasId === target.resourceId) ||
      (effectiveScope === 'folder' &&
        Boolean(effectiveResourceId) &&
        canvasState.activeFolderId === effectiveResourceId);
    if (affectsActiveCanvas) {
      canvasState.setActiveCanvasPermissions({
        canEdit: true,
        accessRole: 'editor',
        pendingRequestId: null,
        ...(effectiveScope === 'folder'
          ? {
              folderCanEdit: true,
              folderAccessRole: 'editor',
              folderPendingRequestId: null,
            }
          : {}),
      });
    }
  };

  const handleSubmit = async () => {
    if (!target || submitting || !effectiveResourceId) return;
    const submitTarget = target;
    setSubmitting(true);
    setErrorText(null);
    try {
      const cleanNote = note.trim().slice(0, 160);
      const res = await requestEditPermissionApi({
        resource_type: effectiveScope,
        resource_id: effectiveResourceId,
        ...(cleanNote ? { message: cleanNote } : {}),
      });
      if (useRequestEditModalStore.getState().target !== submitTarget) return;

      if (res.already_can_edit) {
        unlockActivePermissionsIfMatched();
        target.onSuccess?.({
          requestId: '',
          scope: effectiveScope,
          alreadyCanEdit: true,
        });
        useRuntimeStore
          .getState()
          .showToast('你已拥有编辑权限，可直接协作编辑', 'success');
        closeModal();
        return;
      }

      const reqId = res.request_id || 'pending';
      const canvasState = getCanvasStoreState();
      if (canvasState) {
        const affectsActiveCanvas =
          (target.resourceType === 'canvas' && canvasState.activeCanvasId === target.resourceId) ||
          (effectiveScope === 'folder' &&
            Boolean(effectiveResourceId) &&
            canvasState.activeFolderId === effectiveResourceId);
        if (affectsActiveCanvas) {
          canvasState.setActiveCanvasPermissions({
            pendingRequestId: reqId,
            ...(effectiveScope === 'folder' ? { folderPendingRequestId: reqId } : {}),
          });
        }
      }
      target.onSuccess?.({
        requestId: reqId,
        scope: effectiveScope,
      });
      useRuntimeStore
        .getState()
        .showToast(`已向 ${ownerDisplay} 发送编辑权限申请`, 'success');
      closeModal();
    } catch (err) {
      if (useRequestEditModalStore.getState().target !== submitTarget) return;
      const status = (err as { status?: number } | null)?.status;
      const msg = err instanceof Error ? err.message : '提交编辑权限申请失败';
      if (
        (status === 400 || !status) &&
        (msg.includes('已拥有编辑权限') ||
          msg.includes('无需重复申请') ||
          msg.toLowerCase().includes('already'))
      ) {
        unlockActivePermissionsIfMatched();
        target.onSuccess?.({
          requestId: '',
          scope: effectiveScope,
          alreadyCanEdit: true,
        });
        useRuntimeStore
          .getState()
          .showToast('你已拥有编辑权限，可直接协作编辑', 'success');
        closeModal();
        return;
      }
      setErrorText(msg);
    } finally {
      if (useRequestEditModalStore.getState().target === submitTarget) {
        setSubmitting(false);
      }
    }
  };

  return (
    <Dialog
      open={Boolean(target)}
      onClose={closeModal}
      zIndex={LAYERS.PERMISSION_MODAL}
      disableClose={submitting}
      dataConfirmDialog
      maxWidthClass="max-w-[460px]"
      title={
        <span className="inline-flex items-center gap-2">
          <Lock className="h-4 w-4 text-accent" />
          <span>申请编辑权限</span>
        </span>
      }
      subtitle={`向 ${ownerDisplay} 申请编辑${target?.resourceTitle ? `「${target.resourceTitle}」` : ''}，审批通过后自动解锁。`}
      footer={
        <>
          <Button variant="ghost" disabled={submitting} onClick={closeModal}>
            取消
          </Button>
          <Button
            variant="primary"
            loading={submitting}
            icon={<Send className="h-3.5 w-3.5" />}
            onClick={() => void handleSubmit()}
          >
            发送申请
          </Button>
        </>
      }
    >
      <div className="space-y-4">
        {canChooseProjectScope && (
          <div className="space-y-1.5">
            <div className="text-[12px] font-medium text-fg-muted">申请范围</div>
            <div className="space-y-1.5">
              <button
                type="button"
                onClick={() => setScope('canvas')}
                className={`flex w-full items-center gap-2.5 rounded-[8px] border px-3 py-2.5 text-left transition-colors cursor-pointer ${
                  scope === 'canvas'
                    ? 'border-accent bg-accent-soft text-fg'
                    : 'border-line bg-control/60 text-fg-muted hover:border-line-strong hover:text-fg'
                }`}
              >
                <span
                  className={`flex h-4 w-4 shrink-0 items-center justify-center rounded-full border ${
                    scope === 'canvas' ? 'border-accent bg-accent' : 'border-line-strong'
                  }`}
                >
                  {scope === 'canvas' && <span className="h-1.5 w-1.5 rounded-full bg-accent-fg" />}
                </span>
                <FileEdit className="h-4 w-4 shrink-0 text-fg-muted" />
                <span className="text-[13px] font-medium">仅申请当前画布</span>
              </button>

              <button
                type="button"
                onClick={() => setScope('folder')}
                className={`flex w-full items-center gap-2.5 rounded-[8px] border px-3 py-2.5 text-left transition-colors cursor-pointer ${
                  scope === 'folder'
                    ? 'border-accent bg-accent-soft text-fg'
                    : 'border-line bg-control/60 text-fg-muted hover:border-line-strong hover:text-fg'
                }`}
              >
                <span
                  className={`flex h-4 w-4 shrink-0 items-center justify-center rounded-full border ${
                    scope === 'folder' ? 'border-accent bg-accent' : 'border-line-strong'
                  }`}
                >
                  {scope === 'folder' && <span className="h-1.5 w-1.5 rounded-full bg-accent-fg" />}
                </span>
                <FolderOpen className="h-4 w-4 shrink-0 text-accent" />
                <span className="truncate text-[13px] font-medium">
                  申请整个项目「{folderDisplayName}」（含所有分集画布）
                </span>
              </button>
            </div>
          </div>
        )}

        <div>
          <div className="mb-1.5 flex items-center justify-between">
            <label htmlFor={noteInputId} className="text-[12px] font-medium text-fg-muted">
              备注说明（可选）
            </label>
            <span className="font-mono text-[11px] text-fg-faint tabular-nums">
              {note.length}/160
            </span>
          </div>
          <Input
            id={noteInputId}
            autoFocus
            maxLength={160}
            value={note}
            onChange={(e) => setNote(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === 'Enter' && !e.nativeEvent.isComposing) {
                e.preventDefault();
                void handleSubmit();
              }
            }}
            placeholder="例如：补充第二幕分镜与配音"
          />
        </div>

        {errorText && (
          <div className="rounded-[8px] border border-danger/30 bg-danger/10 px-3 py-2 text-[12px] text-danger">
            {errorText}
          </div>
        )}
      </div>
    </Dialog>
  );
}
