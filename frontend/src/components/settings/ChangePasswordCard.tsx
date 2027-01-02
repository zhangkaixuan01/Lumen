import { MAX_PASSWORD_LENGTH, MIN_NEW_PASSWORD_LENGTH, passwordLength } from '@/lib/passwordPolicy';
import { labelFor } from '@/lib/profileLabels';
import { type FormEvent, useId, useState } from 'react';
import { AlertCircle, Check, Eye, EyeOff, ShieldCheck } from 'lucide-react';
import { Button, Input } from '@/components/ui';
import { changePasswordApi } from '@/lib/api';
import { useAuthStore } from '@/store/useAuthStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import { PANEL_CLS, FieldBlock } from './SettingsFields';

export function ChangePasswordCard() {
  const setSession = useAuthStore((s) => s.setSession);
  const showToast = useRuntimeStore((s) => s.showToast);

  const idPrefix = useId();
  const currentPwId = `${idPrefix}-current-pw`;
  const newPwId = `${idPrefix}-new-pw`;
  const confirmPwId = `${idPrefix}-confirm-pw`;

  const [currentPassword, setCurrentPassword] = useState('');
  const [newPassword, setNewPassword] = useState('');
  const [confirmPassword, setConfirmPassword] = useState('');
  const [showCurrent, setShowCurrent] = useState(false);
  const [showNew, setShowNew] = useState(false);
  const [showConfirm, setShowConfirm] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [errorMsg, setErrorMsg] = useState('');
  const [successMsg, setSuccessMsg] = useState('');

  const tooLong = [currentPassword, newPassword, confirmPassword].some(pw => passwordLength(pw) > MAX_PASSWORD_LENGTH);
  const newTooShort = newPassword.length > 0 && passwordLength(newPassword) < MIN_NEW_PASSWORD_LENGTH;
  const newBlankOnly = passwordLength(newPassword) >= MIN_NEW_PASSWORD_LENGTH && !newPassword.trim();
  const newSameAsCurrent =
    newPassword.length > 0 && currentPassword.length > 0 && newPassword === currentPassword;
  const confirmMismatch = confirmPassword.length > 0 && confirmPassword !== newPassword;

  const canSubmit =
    Boolean(currentPassword) &&
    passwordLength(newPassword) >= MIN_NEW_PASSWORD_LENGTH &&
    Boolean(newPassword.trim()) &&
    confirmPassword === newPassword &&
    newPassword !== currentPassword &&
    !tooLong && !submitting;

  const handleSubmit = async (e: FormEvent) => {
    e.preventDefault();
    setErrorMsg('');
    setSuccessMsg('');

    if (tooLong) return;
    if (!currentPassword) {
      setErrorMsg(labelFor("请输入当前密码"));
      return;
    }
    if (passwordLength(newPassword) < MIN_NEW_PASSWORD_LENGTH || !newPassword.trim()) {
      setErrorMsg(labelFor("新密码长度至少 6 位且不能全为空格"));
      return;
    }
    if (newPassword === currentPassword) {
      setErrorMsg(labelFor("新密码不能与当前密码相同"));
      return;
    }
    if (confirmPassword !== newPassword) {
      setErrorMsg(labelFor("两次输入的新密码不一致"));
      return;
    }

    const curToken = useAuthStore.getState().token;
    setSubmitting(true);
    try {
      const res = await changePasswordApi({
        current_password: currentPassword,
        new_password: newPassword,
      });
      const auth = useAuthStore.getState();
      if (!curToken || auth.token !== curToken || res.user.id !== auth.user?.id) return;
      setSession(res.access_token, res.user);
      if (useAuthStore.getState().token !== res.access_token) return;
      setCurrentPassword('');
      setNewPassword('');
      setConfirmPassword('');
      setShowCurrent(false);
      setShowNew(false);
      setShowConfirm(false);
      setSuccessMsg(labelFor("密码已更新，当前登录会话已自动刷新"));
      showToast(labelFor("密码已更新"), 'success');
    } catch (err) {
      setErrorMsg(err instanceof Error ? err.message : labelFor("修改密码失败，请检查当前密码"));
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div className={PANEL_CLS}>
      <div className="flex items-center gap-2.5">
        <span className="inline-flex h-7 w-7 shrink-0 items-center justify-center rounded-[9px] border border-line bg-control text-fg-muted">
          <ShieldCheck className="h-3.5 w-3.5" />
        </span>
        <h3 className="text-[14px] font-semibold text-fg">{labelFor("账号安全 · 修改密码")}</h3>
      </div>

      <form onSubmit={(e) => void handleSubmit(e)} className="mt-4 space-y-4">
        <div className="grid grid-cols-1 gap-4 md:grid-cols-3">
          <FieldBlock label={labelFor("当前密码")} htmlFor={currentPwId} required>
            <div className="relative">
              <Input
                id={currentPwId}
                type={showCurrent ? 'text' : 'password'}
                autoComplete="current-password"
                value={currentPassword}
                onChange={(e) => {
                  setCurrentPassword(e.target.value);
                  if (errorMsg) setErrorMsg('');
                  if (successMsg) setSuccessMsg('');
                }}
                className="pr-8"
              />
              <button
                type="button"
                aria-label={showCurrent ? labelFor("隐藏当前密码") : labelFor("显示当前密码")}
                title={showCurrent ? labelFor("隐藏密码") : labelFor("显示密码")}
                onClick={() => setShowCurrent((v) => !v)}
                className="absolute top-1/2 right-1.5 inline-flex h-6 w-6 -translate-y-1/2 items-center justify-center rounded-[6px] text-fg-faint hover:bg-hover hover:text-fg cursor-pointer"
              >
                {showCurrent ? <EyeOff className="h-3.5 w-3.5" /> : <Eye className="h-3.5 w-3.5" />}
              </button>
            </div>
          </FieldBlock>

          <FieldBlock
            label={labelFor("新密码")}
            htmlFor={newPwId}
            required
            hint={
              newTooShort ? (
                <span className="text-danger">{labelFor("至少需要 6 位字符")}</span>
              ) : newBlankOnly ? (
                <span className="text-danger">{labelFor("新密码不能全为空格")}</span>
              ) : newSameAsCurrent ? (
                <span className="text-danger">{labelFor("新密码不能与当前密码相同")}</span>
              ) : undefined
            }
          >
            <div className="relative">
              <Input
                id={newPwId}
                type={showNew ? 'text' : 'password'}
                autoComplete="new-password"
                minLength={6}
                invalid={newTooShort || newBlankOnly || newSameAsCurrent}
                value={newPassword}
                onChange={(e) => {
                  setNewPassword(e.target.value);
                  if (errorMsg) setErrorMsg('');
                  if (successMsg) setSuccessMsg('');
                }}
                placeholder={labelFor("至少 6 位新密码")}
                className="pr-8"
              />
              <button
                type="button"
                aria-label={showNew ? labelFor("隐藏新密码") : labelFor("显示新密码")}
                title={showNew ? labelFor("隐藏密码") : labelFor("显示密码")}
                onClick={() => setShowNew((v) => !v)}
                className="absolute top-1/2 right-1.5 inline-flex h-6 w-6 -translate-y-1/2 items-center justify-center rounded-[6px] text-fg-faint hover:bg-hover hover:text-fg cursor-pointer"
              >
                {showNew ? <EyeOff className="h-3.5 w-3.5" /> : <Eye className="h-3.5 w-3.5" />}
              </button>
            </div>
          </FieldBlock>

          <FieldBlock
            label={labelFor("确认新密码")}
            htmlFor={confirmPwId}
            required
            hint={confirmMismatch ? <span className="text-danger">{labelFor("两次输入不一致")}</span> : undefined}
          >
            <div className="relative">
              <Input
                id={confirmPwId}
                type={showConfirm ? 'text' : 'password'}
                autoComplete="new-password"
                minLength={6}
                invalid={confirmMismatch}
                value={confirmPassword}
                onChange={(e) => {
                  setConfirmPassword(e.target.value);
                  if (errorMsg) setErrorMsg('');
                  if (successMsg) setSuccessMsg('');
                }}
                className="pr-8"
              />
              <button
                type="button"
                aria-label={showConfirm ? labelFor("隐藏确认密码") : labelFor("显示确认密码")}
                title={showConfirm ? labelFor("隐藏密码") : labelFor("显示密码")}
                onClick={() => setShowConfirm((v) => !v)}
                className="absolute top-1/2 right-1.5 inline-flex h-6 w-6 -translate-y-1/2 items-center justify-center rounded-[6px] text-fg-faint hover:bg-hover hover:text-fg cursor-pointer"
              >
                {showConfirm ? <EyeOff className="h-3.5 w-3.5" /> : <Eye className="h-3.5 w-3.5" />}
              </button>
            </div>
          </FieldBlock>
        </div>

        <div className="flex flex-wrap items-center justify-between gap-3 pt-1">
          {(tooLong || errorMsg || successMsg) && (
            <div className="min-w-0 flex-1 text-[12px]">
              {tooLong || errorMsg ? (
                <span role="alert" className="inline-flex items-center gap-1.5 text-danger">
                  <AlertCircle className="h-3.5 w-3.5 shrink-0" />
                  <span>{tooLong ? labelFor('密码不能超过 128 个字符') : errorMsg}</span>
                </span>
              ) : (
                <span className="inline-flex items-center gap-1.5 text-ok">
                  <Check className="h-3.5 w-3.5 shrink-0" />
                  <span>{successMsg}</span>
                </span>
              )}
            </div>
          )}

          <Button
            type="submit"
            variant="secondary"
            size="md"
            loading={submitting}
            disabled={!canSubmit}
            className="ml-auto"
          >
            {labelFor("更新密码")}
          </Button>
        </div>
      </form>
    </div>
  );
}
