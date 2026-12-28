import { labelFor } from '@/lib/profileLabels';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Camera, Loader2, LogOut, Upload } from 'lucide-react';
import { Avatar, Button, Input, Textarea } from '@/components/ui';
import { deleteUserAvatarApi, updateUserProfileApi, uploadUserAvatarApi } from '@/lib/api';
import { useAuthStore } from '@/store/useAuthStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import { PANEL_CLS, FieldBlock } from './SettingsFields';
import { MAX_AVATAR_FILE_BYTES, type AvatarCropSource, AvatarCropModal } from './AvatarCropModal';
import { ChangePasswordCard } from './ChangePasswordCard';

export function ProfileSection({
  registerSave,
  onDirtyChange,
  onSubmitEnter,
  onRequestLogout,
}: {
  registerSave: (fn: (() => Promise<void>) | null) => void;
  onDirtyChange: (dirty: boolean) => void;
  onSubmitEnter: () => void;
  onRequestLogout: () => void;
}) {
  const user = useAuthStore((s) => s.user);
  const token = useAuthStore((s) => s.token);
  const setSession = useAuthStore((s) => s.setSession);
  const showToast = useRuntimeStore((s) => s.showToast);

  const [nickname, setNickname] = useState(user?.nickname ?? '');
  const [bio, setBio] = useState(user?.preferences?.bio ?? '');
  const [email, setEmail] = useState(user?.email ?? '');
  const [phone, setPhone] = useState(user?.phone ?? '');
  const [cropSource, setCropSource] = useState<AvatarCropSource | null>(null);
  const [avatarBusy, setAvatarBusy] = useState(false);
  const [avatarDragOver, setAvatarDragOver] = useState(false);

  const avatarInputRef = useRef<HTMLInputElement | null>(null);
  const syncedUserIdRef = useRef<string | undefined>(user?.id);

  useEffect(() => {
    if (syncedUserIdRef.current !== user?.id) {
      syncedUserIdRef.current = user?.id;
      setNickname(user?.nickname ?? '');
      setBio(user?.preferences?.bio ?? '');
      setEmail(user?.email ?? '');
      setPhone(user?.phone ?? '');
    }
  }, [user]);

  const mountedRef = useRef(true);
  const pendingProbeRef = useRef<{ probe: HTMLImageElement; objectUrl: string } | null>(null);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      const pending = pendingProbeRef.current;
      if (pending) {
        pending.probe.onload = null;
        pending.probe.onerror = null;
        URL.revokeObjectURL(pending.objectUrl);
        pendingProbeRef.current = null;
      }
    };
  }, []);

  useEffect(() => {
    return () => {
      if (cropSource?.objectUrl) {
        URL.revokeObjectURL(cropSource.objectUrl);
      }
    };
  }, [cropSource]);

  const closeCropModal = useCallback(() => {
    setCropSource(null);
  }, []);

  const handleSelectAvatarFile = useCallback(
    (file: File | null | undefined) => {
      if (!file) return;
      const allowedTypes = ['image/jpeg', 'image/png', 'image/webp', 'image/gif'];
      const extOk = /\.(jpe?g|png|webp|gif)$/i.test(file.name || '');
      if (!allowedTypes.includes(file.type.toLowerCase()) && !extOk) {
        showToast(labelFor("仅支持 JPG、PNG、WEBP 或 GIF 格式的图片"), 'warning');
        return;
      }
      if (file.size > MAX_AVATAR_FILE_BYTES) {
        showToast(labelFor("头像图片大小不能超过 10MB"), 'warning');
        return;
      }
      if (pendingProbeRef.current) {
        pendingProbeRef.current.probe.onload = null;
        pendingProbeRef.current.probe.onerror = null;
        URL.revokeObjectURL(pendingProbeRef.current.objectUrl);
        pendingProbeRef.current = null;
      }
      const objectUrl = URL.createObjectURL(file);
      const probe = new Image();
      pendingProbeRef.current = { probe, objectUrl };
      probe.onload = () => {
        if (pendingProbeRef.current?.objectUrl === objectUrl) {
          pendingProbeRef.current = null;
        }
        if (!mountedRef.current) {
          URL.revokeObjectURL(objectUrl);
          return;
        }
        setCropSource({
          file,
          objectUrl,
          naturalW: Math.max(1, probe.naturalWidth || 256),
          naturalH: Math.max(1, probe.naturalHeight || 256),
        });
      };
      probe.onerror = () => {
        if (pendingProbeRef.current?.objectUrl === objectUrl) {
          pendingProbeRef.current = null;
        }
        URL.revokeObjectURL(objectUrl);
        if (!mountedRef.current) return;
        showToast(labelFor("无法读取该图片文件，请更换其他图片"), 'warning');
      };
      probe.src = objectUrl;
    },
    [showToast],
  );

  const handleUploadCroppedAvatar = useCallback(
    async (blob: File | Blob, filename: string) => {
      const curToken = token;
      if (!curToken) return;
      setAvatarBusy(true);
      try {
        const updated = await uploadUserAvatarApi(blob, filename);
        if (useAuthStore.getState().token === curToken) {
          setSession(curToken, updated);
        }
        closeCropModal();
        showToast(labelFor("头像已更新"), 'success');
      } catch (err) {
        showToast(err instanceof Error ? err.message : labelFor("上传头像失败"), 'warning');
      } finally {
        setAvatarBusy(false);
      }
    },
    [closeCropModal, setSession, showToast, token],
  );

  const handleResetDefaultAvatar = useCallback(async () => {
    const curToken = token;
    if (!curToken || avatarBusy || !user?.avatar_url) return;
    setAvatarBusy(true);
    try {
      const updated = await deleteUserAvatarApi();
      if (useAuthStore.getState().token === curToken) {
        setSession(curToken, updated);
      }
      showToast(labelFor("已恢复默认头像"), 'success');
    } catch (err) {
      showToast(err instanceof Error ? err.message : labelFor("恢复默认头像失败"), 'warning');
    } finally {
      setAvatarBusy(false);
    }
  }, [avatarBusy, setSession, showToast, token, user?.avatar_url]);

  const isDirty = useMemo(() => {
    const savedNickname = user?.nickname ?? '';
    const savedBio = user?.preferences?.bio ?? '';
    const savedEmail = user?.email ?? '';
    const savedPhone = user?.phone ?? '';
    return (
      nickname !== savedNickname ||
      bio !== savedBio ||
      email !== savedEmail ||
      phone !== savedPhone
    );
  }, [nickname, bio, email, phone, user]);

  useEffect(() => {
    onDirtyChange(isDirty);
    return () => onDirtyChange(false);
  }, [isDirty, onDirtyChange]);

  const save = useCallback(async () => {
    const curToken = token;
    if (!curToken) return;
    if (!nickname.trim()) throw new Error(labelFor("昵称不能为空"));
    const updated = await updateUserProfileApi({
      nickname: nickname.trim(),
      bio: bio.trim(),
      email: email.trim(),
      phone: phone.trim(),
    });
    if (useAuthStore.getState().token !== curToken) return;
    setSession(curToken, updated);
    setNickname(updated.nickname);
    setBio(updated.preferences?.bio ?? '');
    setEmail(updated.email ?? '');
    setPhone(updated.phone ?? '');
  }, [token, nickname, bio, email, phone, setSession]);

  useEffect(() => {
    registerSave(save);
    return () => registerSave(null);
  }, [registerSave, save]);

  const displayName = nickname.trim() || user?.username || 'U';
  const hasCustomAvatar = Boolean(user?.avatar_url?.trim());

  return (
    <div className="space-y-4">
      <div className={PANEL_CLS}>
      <input
        ref={avatarInputRef}
        type="file"
        accept="image/png,image/jpeg,image/webp,image/gif"
        className="hidden"
        onChange={(e) => {
          const picked = e.target.files?.[0];
          e.target.value = '';
          handleSelectAvatarFile(picked);
        }}
      />

      {/* Identity & Avatar Header */}
      <div className="flex flex-wrap items-center justify-between gap-4">
        <div className="flex min-w-0 items-center gap-4">
          <button
            type="button"
            disabled={avatarBusy}
            title={labelFor("点击或拖入图片更换头像")}
            aria-label={labelFor("更换头像")}
            onClick={() => avatarInputRef.current?.click()}
            onDragOver={(e) => {
              e.preventDefault();
              setAvatarDragOver(true);
            }}
            onDragLeave={() => setAvatarDragOver(false)}
            onDrop={(e) => {
              e.preventDefault();
              setAvatarDragOver(false);
              handleSelectAvatarFile(e.dataTransfer.files?.[0]);
            }}
            className={`group relative inline-flex h-14 w-14 shrink-0 items-center justify-center rounded-full ring-2 transition duration-150 cursor-pointer disabled:pointer-events-none ${
              avatarDragOver
                ? 'ring-accent ring-offset-2 ring-offset-panel'
                : 'ring-line hover:ring-line-strong'
            }`}
          >
            <Avatar src={user?.avatar_url} name={displayName} seed={user?.id} size={56} />
            <span
              className={`absolute inset-0 flex items-center justify-center rounded-full bg-black/42 text-white backdrop-blur-[1px] transition-opacity duration-150 ${
                avatarBusy ? 'opacity-100' : 'opacity-0 group-hover:opacity-100'
              }`}
            >
              {avatarBusy ? (
                <Loader2 className="h-4 w-4 animate-spin" />
              ) : (
                <Camera className="h-4 w-4" />
              )}
            </span>
          </button>

          <div className="min-w-0">
            <div className="truncate text-[15px] font-semibold text-fg">{displayName}</div>
            <div className="mt-0.5 truncate text-[12px] text-fg-faint">
              @{user?.username ?? 'user'}
              {bio.trim() ? ` · ${bio.trim()}` : ''}
            </div>
            <div className="mt-2 flex flex-wrap items-center gap-2">
              <Button
                variant="secondary"
                size="sm"
                disabled={avatarBusy}
                title={labelFor("支持 JPG / PNG / WEBP / GIF（最大 10MB）")}
                icon={<Upload className="h-3.5 w-3.5" />}
                onClick={() => avatarInputRef.current?.click()}
              >
                {labelFor("更换头像")}
              </Button>
              {hasCustomAvatar && (
                <Button
                  variant="ghost"
                  size="sm"
                  disabled={avatarBusy}
                  onClick={() => void handleResetDefaultAvatar()}
                >
                  {labelFor("恢复默认")}
                </Button>
              )}
            </div>
          </div>
        </div>

        <Button
          variant="ghost"
          size="sm"
          icon={<LogOut className="h-3.5 w-3.5" />}
          onClick={onRequestLogout}
        >
          {labelFor("退出登录")}
        </Button>
      </div>

      {cropSource && (
        <AvatarCropModal
          source={cropSource}
          saving={avatarBusy}
          onCancel={closeCropModal}
          onConfirm={handleUploadCroppedAvatar}
        />
      )}

      <div className="my-4 h-px bg-line" />

      {/* 2-Column Stacked Field Grid */}
      <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
        <FieldBlock label={labelFor("昵称")} required>
          <Input
            value={nickname}
            maxLength={100}
            invalid={nickname.trim().length === 0 && nickname !== (user?.nickname ?? '')}
            onChange={(e) => setNickname(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === 'Enter' && !e.nativeEvent.isComposing) {
                e.preventDefault();
                onSubmitEnter();
              }
            }}
            placeholder={labelFor("你的显示昵称")}
          />
        </FieldBlock>

        <FieldBlock label={labelFor("用户名")} meta={labelFor("创建后不可修改")}>
          <Input
            value={user?.username ?? ''}
            disabled
            className="cursor-not-allowed font-mono"
          />
        </FieldBlock>

        <FieldBlock label={labelFor("邮箱")}>
          <Input
            type="email"
            value={email}
            onChange={(e) => setEmail(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === 'Enter' && !e.nativeEvent.isComposing) {
                e.preventDefault();
                onSubmitEnter();
              }
            }}
            placeholder="name@example.com"
          />
        </FieldBlock>

        <FieldBlock label={labelFor("手机号")}>
          <Input
            type="tel"
            value={phone}
            onChange={(e) => setPhone(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === 'Enter' && !e.nativeEvent.isComposing) {
                e.preventDefault();
                onSubmitEnter();
              }
            }}
            placeholder={labelFor("选填")}
          />
        </FieldBlock>

        <FieldBlock
          label={labelFor("个人简介")}
          meta={`${bio.length} / 200`}
          className="md:col-span-2"
        >
          <Textarea
            value={bio}
            maxLength={200}
            rows={3}
            onChange={(e) => setBio(e.target.value)}
            placeholder={labelFor("一句话介绍你的创作方向或协作角色")}
            className="resize-none"
          />
        </FieldBlock>
      </div>
      </div>

      <ChangePasswordCard />
    </div>
  );
}
