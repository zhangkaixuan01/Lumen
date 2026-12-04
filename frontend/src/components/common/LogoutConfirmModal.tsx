import { Button, Dialog } from '@/components/ui';
import { useI18n } from '@/lib/i18n';
import { LAYERS } from '@/lib/layers';

interface LogoutConfirmModalProps {
  open: boolean;
  onCancel: () => void;
  onConfirm: () => void;
}

export function LogoutConfirmModal({ open, onCancel, onConfirm }: LogoutConfirmModalProps) {
  const { t } = useI18n();

  return (
    <Dialog
      open={open}
      onClose={onCancel}
      title={t.userMenu.logoutConfirmTitle}
      maxWidthClass="max-w-[384px]"
      zIndex={LAYERS.CONFIRM_DIALOG}
      dataConfirmDialog
      footer={
        <>
          <Button variant="ghost" onClick={onCancel}>
            {t.userMenu.logoutConfirmCancel}
          </Button>
          <Button variant="danger" onClick={onConfirm}>
            {t.userMenu.logoutConfirmAction}
          </Button>
        </>
      }
    >
      <p className="text-[13px] leading-relaxed text-fg-muted">
        {t.userMenu.logoutConfirmMessage}
      </p>
    </Dialog>
  );
}
