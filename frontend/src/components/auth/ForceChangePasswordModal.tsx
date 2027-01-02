import { useModalFocus } from '@/hooks/useDialogFocus';
import { MAX_PASSWORD_LENGTH, MIN_NEW_PASSWORD_LENGTH, passwordLength } from '@/lib/passwordPolicy';
import { useCopy } from '@/lib/localeText';
import { labelFor } from '@/lib/profileLabels';
import { type FormEvent, useId, useState } from 'react';
import { AlertCircle, Eye, EyeOff, KeyRound, LogOut } from 'lucide-react';
import { changePasswordApi } from '@/api';
import { continueAfterAuth } from '@/components/auth/postAuthRedirect';
import { LumenLogo } from '@/components/common/LumenLogo';
import { Button, Input } from '@/components/ui';
import { useEscapeLayer } from '@/hooks/useEscapeLayer';
import { useI18n } from '@/lib/i18n';
import { LAYERS } from '@/lib/layers';
import { useAuthStore } from '@/store/useAuthStore';
import { useNavigationStore } from '@/store/useNavigationStore';
import { usePreferencesStore } from '@/store/usePreferencesStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';

/**
 * Non-dismissible full-screen gate displayed whenever `user.must_change_password === true`
 * (e.g. default bootstrapped `admin` account on first sign-in).
 */
export function ForceChangePasswordModal() {
  const user = useAuthStore((s) => s.user);
  const setSession = useAuthStore((s) => s.setSession);
  const logout = useAuthStore((s) => s.logout);
  const goHome = useNavigationStore((s) => s.goHome);
  const showToast = useRuntimeStore((s) => s.showToast);
  const resolvedTheme = usePreferencesStore((s) => s.resolvedTheme);
  const { t } = useI18n();
  const copy = useCopy();

  const idPrefix = useId();
  const currentPwId = `${idPrefix}-current-password`;
  const newPwId = `${idPrefix}-new-password`;
  const confirmPwId = `${idPrefix}-confirm-password`;

  const [currentPassword, setCurrentPassword] = useState('');
  const [newPassword, setNewPassword] = useState('');
  const [confirmPassword, setConfirmPassword] = useState('');
  const [showCurrent, setShowCurrent] = useState(false);
  const [showNew, setShowNew] = useState(false);
  const [showConfirm, setShowConfirm] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<{ field: string; message: string } | null>(null);
  const errorId = `${idPrefix}-error`;
  const modal = useModalFocus(true);
  const reject = (field: string, message: string) => {
    setError({ field, message });
    document.getElementById(field)?.focus();
  };
  const errorProps = (field: string) => ({
    invalid: error?.field === field,
    'aria-invalid': error?.field === field || undefined,
    'aria-describedby': error?.field === field ? errorId : undefined,
    readOnly: submitting,
  });

  // Absorb ESC so the user cannot dismiss this security gate
  useEscapeLayer(true, () => true, LAYERS.MODAL + 20);

  const handleLogout = () => {
    logout();
    goHome();
  };

  const handleSubmit = async (e: FormEvent) => {
    e.preventDefault();
    if (submitting) return;
    setError(null);

    if (!currentPassword) {
      reject(currentPwId, labelFor('请输入当前密码'));
      return;
    }
    for (const [field, value] of [[currentPwId, currentPassword], [newPwId, newPassword], [confirmPwId, confirmPassword]]) {
      if (passwordLength(value) > MAX_PASSWORD_LENGTH) {
        reject(field, labelFor('密码不能超过 128 个字符'));
        return;
      }
    }
    if (passwordLength(newPassword) < MIN_NEW_PASSWORD_LENGTH || !newPassword.trim()) {
      reject(newPwId, labelFor('新密码长度至少 6 位且不能全为空格'));
      return;
    }
    if (newPassword === currentPassword) {
      reject(newPwId, labelFor('新密码不能与当前密码相同'));
      return;
    }
    if (newPassword !== confirmPassword) {
      reject(confirmPwId, labelFor('两次输入的新密码不一致'));
      return;
    }

    const token = useAuthStore.getState().token;
    setSubmitting(true);
    let res: Awaited<ReturnType<typeof changePasswordApi>>;
    try {
      res = await changePasswordApi({
        current_password: currentPassword,
        new_password: newPassword,
      });
    } catch (err) {
      if (token && useAuthStore.getState().token === token) {
        const status = (err as { status?: number } | null)?.status;
        if (status === 401) {
          // The shared client revalidates /auth/me. Never log out a newer session.
          setCurrentPassword('');
          setNewPassword('');
          setConfirmPassword('');
          setShowCurrent(false);
          setShowNew(false);
          setShowConfirm(false);
        }
        reject(currentPwId, status === 400 && err instanceof Error && err.message === '当前密码不正确'
          ? labelFor('当前密码不正确')
          : copy('修改密码失败，请重试', '變更密碼失敗，請重試', 'Could not change password. Try again.'));
      }
      setSubmitting(false);
      return;
    }

    if (!token || useAuthStore.getState().token !== token || res.user.id !== user?.id) {
      setSubmitting(false);
      return;
    }
    useAuthStore.getState().setCompletingPostAuth(true);
    try {
      setSession(res.access_token, res.user);
      if (useAuthStore.getState().token !== res.access_token) return;
      showToast(labelFor('密码已更新'), 'success');

      if (typeof window !== 'undefined' && window.location.hash.startsWith('#canvas/')) {
        // Hydrate deep-link before clearing completingPostAuth so AuthPage never flashes
        const rawTarget = window.location.hash.slice('#canvas/'.length);
        if (useAuthStore.getState().pendingIntent?.type === 'enter_canvas') {
          useAuthStore.getState().consumePendingIntent();
        }
        if (rawTarget) {
          const cleanId = rawTarget.split('?')[0];
          const navState = useNavigationStore.getState();
          if (cleanId && cleanId !== navState.activeCanvasId && cleanId !== navState.openingCanvasId) {
            try {
              await navState.openCanvasInWorkspace(rawTarget);
            } catch (err) {
              showToast(err instanceof Error ? err.message : copy('打开画布失败', '開啟畫布失敗', 'Could not open canvas'), 'warning');
              goHome();
            }
          }
        }
        return;
      }

      await continueAfterAuth({
        untitledCanvasTitle: t.workspace.untitledCanvas,
        createFailedToast: t.workspace.toastCreateFailed,
        fallbackIfAuthOnly: true,
      });
    } finally {
      useAuthStore.getState().setCompletingPostAuth(false);
      setSubmitting(false);
    }
  };

  return (
    <div
      {...modal}
      aria-labelledby="force-change-pw-title"
      style={{ zIndex: LAYERS.MODAL + 20 }}
      className="fixed inset-0 flex overflow-y-auto items-start justify-center bg-canvas px-4 py-8 text-fg"
    >
      <div
        aria-hidden="true"
        style={{
          background:
            'radial-gradient(640px 280px at 50% 10%, rgba(110, 175, 254, 0.14), transparent 72%), radial-gradient(520px 240px at 80% 85%, rgba(148, 150, 253, 0.12), transparent 72%)',
        }}
        className="pointer-events-none fixed inset-0"
      />

      <div className="relative z-10 my-auto w-full max-w-[440px] rounded-[20px] border border-line bg-panel p-6 shadow-lm-lg sm:p-7">
        <div className="mb-5 flex items-center justify-between">
          <LumenLogo size={20} tone={resolvedTheme === 'dark' ? 'light' : 'dark'} showWordmark />
          <span className="min-w-0 truncate text-[13px] text-fg-muted">{user?.username}</span>
        </div>

        <h1
          id="force-change-pw-title"
          className="text-[18px] font-semibold tracking-[-0.015em] text-fg"
        >
          {copy('请先修改初始密码', '請先變更初始密碼', 'Change your initial password')}
        </h1>
        <form onChange={() => setError(null)} onSubmit={(e) => void handleSubmit(e)} className="mt-5 space-y-4">
          <div>
            <label
              htmlFor={currentPwId}
              className="mb-1.5 block text-[12px] font-medium text-fg-muted"
            >
              {labelFor('当前密码')}
            </label>
            <div className="relative">
              <Input
                id={currentPwId}
                {...errorProps(currentPwId)}
                type={showCurrent ? 'text' : 'password'}
                value={currentPassword}
                onChange={(e) => setCurrentPassword(e.target.value)}
                autoComplete="current-password"
                data-dialog-initial
                className="pr-9"
              />
              <button
                type="button"
                onClick={() => setShowCurrent((v) => !v)}
                aria-label={showCurrent ? labelFor('隐藏当前密码') : labelFor('显示当前密码')}
                className="absolute top-1/2 right-2.5 -translate-y-1/2 text-fg-faint hover:text-fg cursor-pointer"
              >
                {showCurrent ? <EyeOff className="h-4 w-4" /> : <Eye className="h-4 w-4" />}
              </button>
            </div>
          </div>

          <div>
            <label
              htmlFor={newPwId}
              className="mb-1.5 block text-[12px] font-medium text-fg-muted"
            >
              {copy('新密码（至少 6 位）', '新密碼（至少 6 個字元）', 'New password (at least 6 characters)')}
            </label>
            <div className="relative">
              <Input
                id={newPwId}
                {...errorProps(newPwId)}
                type={showNew ? 'text' : 'password'}
                value={newPassword}
                onChange={(e) => setNewPassword(e.target.value)}
                autoComplete="new-password"
                className="pr-9"
              />
              <button
                type="button"
                onClick={() => setShowNew((v) => !v)}
                aria-label={showNew ? labelFor('隐藏新密码') : labelFor('显示新密码')}
                className="absolute top-1/2 right-2.5 -translate-y-1/2 text-fg-faint hover:text-fg cursor-pointer"
              >
                {showNew ? <EyeOff className="h-4 w-4" /> : <Eye className="h-4 w-4" />}
              </button>
            </div>
          </div>

          <div>
            <label
              htmlFor={confirmPwId}
              className="mb-1.5 block text-[12px] font-medium text-fg-muted"
            >
              {labelFor('确认新密码')}
            </label>
            <div className="relative">
              <Input
                id={confirmPwId}
                {...errorProps(confirmPwId)}
                type={showConfirm ? 'text' : 'password'}
                value={confirmPassword}
                onChange={(e) => setConfirmPassword(e.target.value)}
                autoComplete="new-password"
                className="pr-9"
              />
              <button
                type="button"
                onClick={() => setShowConfirm((v) => !v)}
                aria-label={showConfirm ? labelFor('隐藏确认密码') : labelFor('显示确认密码')}
                className="absolute top-1/2 right-2.5 -translate-y-1/2 text-fg-faint hover:text-fg cursor-pointer"
              >
                {showConfirm ? <EyeOff className="h-4 w-4" /> : <Eye className="h-4 w-4" />}
              </button>
            </div>
          </div>

          {error && (
            <div
              id={errorId}
              role="alert"
              className="flex items-start gap-2 rounded-[10px] border border-danger/30 bg-danger/10 px-3 py-2 text-[12.5px] text-danger"
            >
              <AlertCircle className="mt-0.5 h-4 w-4 shrink-0" />
              <span>{error.message}</span>
            </div>
          )}

          <div className="flex items-center justify-between gap-3 pt-1">
            <Button
              type="button"
              variant="ghost"
              size="sm"
              onClick={handleLogout}
              disabled={submitting}
              className="text-fg-muted hover:text-fg"
            >
              <LogOut className="h-3.5 w-3.5" />
              {labelFor('退出登录')}
            </Button>

            <Button type="submit" variant="primary" disabled={submitting}>
              <KeyRound className="h-4 w-4" />
              {submitting ? copy('正在保存…', '正在儲存…', 'Saving…') : copy('确认修改并进入', '確認變更並進入', 'Change password and continue')}
            </Button>
          </div>
        </form>
      </div>
    </div>
  );
}
