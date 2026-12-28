import { Button, Dialog } from '@/components/ui';
import { LAYERS } from '@/lib/layers';

export interface ConfirmDialogModalProps {
  open: boolean;
  title: string;
  description: string;
  confirmLabel?: string;
  cancelLabel?: string;
  danger?: boolean;
  loading?: boolean;
  confirmDisabled?: boolean;
  onCancel: () => void;
  onConfirm: () => void;
}

export function ConfirmDialogModal({
  open,
  title,
  description,
  confirmLabel = '确认删除',
  cancelLabel = '取消',
  danger = true,
  loading = false,
  confirmDisabled = false,
  onCancel,
  onConfirm,
}: ConfirmDialogModalProps) {
  return (
    <Dialog
      open={open}
      onClose={onCancel}
      title={title}
      maxWidthClass="max-w-[420px]"
      zIndex={LAYERS.CONFIRM_DIALOG}
      disableClose={loading}
      dataConfirmDialog
      footer={
        <>
          <Button variant="ghost" disabled={loading} onClick={onCancel}>
            {cancelLabel}
          </Button>
          <Button
            variant={danger ? 'danger' : 'primary'}
            loading={loading}
            disabled={confirmDisabled || loading}
            onClick={onConfirm}
          >
            {confirmLabel}
          </Button>
        </>
      }
    >
      <p className="max-h-[50vh] overflow-y-auto whitespace-pre-line break-words text-[13px] leading-relaxed text-fg-muted">{description}</p>
    </Dialog>
  );
}
