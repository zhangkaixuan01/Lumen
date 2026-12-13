import { useCallback, useEffect, useId, useRef, useState } from 'react';
import {
  Check,
  Copy,
  KeyRound,
  LogOut,
  RefreshCw,
  UserMinus,
  UserPlus,
  Users,
} from 'lucide-react';
import { ConfirmDialogModal } from '@/components/common/ConfirmDialogModal';
import {
  Avatar,
  Badge,
  Button,
  Dialog,
  Input,
  SegmentedControl,
  Skeleton,
} from '@/components/ui';
import {
  addTeamMemberApi,
  fetchTeamMembersApi,
  joinTeamByCodeApi,
  removeTeamMemberApi,
  resetTeamInviteCodeApi,
} from '@/lib/api';
import { LAYERS } from '@/lib/layers';
import { getCanvasStoreState } from '@/store/canvasStoreRegistry';
import { useAuthStore } from '@/store/useAuthStore';
import { useNavigationStore } from '@/store/useNavigationStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import { useTeamStore } from '@/store/useTeamStore';
import type { TeamItem, TeamMemberItem } from '@/types/canvas';

export interface TeamMembersModalProps {
  open: boolean;
  initialMode?: 'manage' | 'join';
  team?: TeamItem | null;
  onClose: () => void;
  onChanged?: () => void;
}

export function TeamMembersModal({
  open,
  initialMode = 'manage',
  team: explicitTeam,
  onClose,
  onChanged,
}: TeamMembersModalProps) {
  const currentUser = useAuthStore((s) => s.user);
  const teams = useTeamStore((s) => s.teams);
  const activeTeamId = useTeamStore((s) => s.activeTeamId);
  const loadTeams = useTeamStore((s) => s.loadTeams);
  const setActiveTeamId = useTeamStore((s) => s.setActiveTeamId);
  const enterWorkspace = useNavigationStore((s) => s.enterWorkspace);

  const resolvedTeam =
    (explicitTeam ? (teams.find((t) => t.id === explicitTeam.id) ?? explicitTeam) : null) ??
    teams.find((t) => t.id === activeTeamId) ??
    teams.find((t) => t.is_default) ??
    teams[0] ??
    null;

  const isTeamOwner = Boolean(
    resolvedTeam &&
      (resolvedTeam.role === 'owner' ||
        (currentUser?.id && resolvedTeam.owner_id === currentUser.id)),
  );

  const [mode, setMode] = useState<'manage' | 'join'>(initialMode);
  const [members, setMembers] = useState<TeamMemberItem[]>([]);
  const [loadingMembers, setLoadingMembers] = useState(false);
  const [inviteIdentifier, setInviteIdentifier] = useState('');
  const [inviting, setInviting] = useState(false);
  const [removingUserId, setRemovingUserId] = useState<string | null>(null);
  const [inviteCode, setInviteCode] = useState<string>(resolvedTeam?.invite_code ?? '');
  const [copiedCode, setCopiedCode] = useState(false);
  const [resettingCode, setResettingCode] = useState(false);

  const [joinCodeInput, setJoinCodeInput] = useState('');
  const [joiningTeam, setJoiningTeam] = useState(false);

  const [feedback, setFeedback] = useState<{ kind: 'success' | 'error'; text: string } | null>(
    null,
  );
  const [pendingConfirm, setPendingConfirm] = useState<
    | { kind: 'remove_member'; member: TeamMemberItem }
    | { kind: 'leave_team'; member: TeamMemberItem }
    | { kind: 'reset_code' }
    | null
  >(null);
  const copyTimerRef = useRef<number | null>(null);
  const memberReqSeqRef = useRef(0);
  const inviteMemberInputId = useId();
  const joinCodeInputId = useId();

  const effectiveMode: 'manage' | 'join' = resolvedTeam ? mode : 'join';

  useEffect(() => {
    memberReqSeqRef.current += 1;
    setMembers([]);
  }, [resolvedTeam?.id]);

  useEffect(() => {
    if (open) {
      setMode(resolvedTeam ? initialMode : 'join');
      setFeedback(null);
      setPendingConfirm(null);
      setInviteIdentifier('');
      setJoinCodeInput('');
      setCopiedCode(false);
    }
  }, [open, initialMode, resolvedTeam?.id]);

  useEffect(() => {
    setInviteCode(resolvedTeam?.invite_code ?? '');
  }, [resolvedTeam?.id, resolvedTeam?.invite_code]);

  useEffect(() => {
    return () => {
      if (copyTimerRef.current !== null) {
        window.clearTimeout(copyTimerRef.current);
      }
    };
  }, []);

  const refreshMembers = useCallback(async () => {
    const teamId = resolvedTeam?.id;
    if (!teamId) return;
    const reqSeq = ++memberReqSeqRef.current;
    setLoadingMembers(true);
    try {
      const list = await fetchTeamMembersApi(teamId);
      if (reqSeq !== memberReqSeqRef.current) return;
      setMembers(list);
    } catch (err) {
      if (reqSeq !== memberReqSeqRef.current) return;
      setFeedback({
        kind: 'error',
        text: err instanceof Error ? err.message : '加载团队成员失败',
      });
    } finally {
      if (reqSeq === memberReqSeqRef.current) {
        setLoadingMembers(false);
      }
    }
  }, [resolvedTeam?.id]);

  useEffect(() => {
    if (!open || effectiveMode !== 'manage' || !resolvedTeam?.id) return;
    void refreshMembers();
  }, [open, effectiveMode, resolvedTeam?.id, refreshMembers]);

  const handleAddMember = async () => {
    const clean = inviteIdentifier.trim().replace(/^@/, '');
    if (!clean || !resolvedTeam?.id || inviting) return;
    setInviting(true);
    setFeedback(null);
    try {
      const added = await addTeamMemberApi(resolvedTeam.id, clean);
      setInviteIdentifier('');
      await Promise.all([refreshMembers(), loadTeams().catch(() => {})]);
      onChanged?.();
      const label = added?.nickname || added?.username || clean;
      setFeedback({ kind: 'success', text: `已邀请 ${label} 加入团队` });
    } catch (err) {
      setFeedback({
        kind: 'error',
        text: err instanceof Error ? err.message : '邀请成员失败',
      });
    } finally {
      setInviting(false);
    }
  };

  const handleRemoveOrLeave = async (member: TeamMemberItem, isSelfLeave: boolean) => {
    if (!resolvedTeam?.id || removingUserId) return;
    const targetTeamId = resolvedTeam.id;
    setRemovingUserId(member.user_id);
    setFeedback(null);
    try {
      await removeTeamMemberApi(targetTeamId, member.user_id);
      await loadTeams().catch(() => {});
      if (isSelfLeave) {
        const nav = useNavigationStore.getState();
        nav.setWorkspaceFolder(null);
        const cs = getCanvasStoreState();
        const activeCanvas = cs?.canvases.find((c) => c.id === cs.activeCanvasId);
        if (
          nav.currentView === 'canvas' &&
          cs?.activeSpaceType === 'team' &&
          (!activeCanvas?.team_id || activeCanvas.team_id === targetTeamId)
        ) {
          nav.enterWorkspace({ space: 'team', folder: null });
        }
        onChanged?.();
        useRuntimeStore.getState().showToast(`已退出团队「${resolvedTeam.name}」`, 'info');
        onClose();
        return;
      }
      onChanged?.();
      await refreshMembers();
      setFeedback({
        kind: 'success',
        text: `已将 ${member.nickname || member.username} 移出团队`,
      });
    } catch (err) {
      setFeedback({
        kind: 'error',
        text: err instanceof Error ? err.message : isSelfLeave ? '退出团队失败' : '移出成员失败',
      });
    } finally {
      setRemovingUserId(null);
    }
  };

  const handleCopyInviteCode = async () => {
    if (!inviteCode) return;
    await navigator.clipboard?.writeText(inviteCode).catch(() => {});
    setCopiedCode(true);
    if (copyTimerRef.current !== null) {
      window.clearTimeout(copyTimerRef.current);
    }
    copyTimerRef.current = window.setTimeout(() => {
      setCopiedCode(false);
      copyTimerRef.current = null;
    }, 1800);
  };

  const handleResetInviteCode = async () => {
    if (!resolvedTeam?.id || resettingCode) return;
    setResettingCode(true);
    setFeedback(null);
    try {
      const res = await resetTeamInviteCodeApi(resolvedTeam.id);
      if (res.invite_code) {
        setInviteCode(res.invite_code);
      }
      await loadTeams().catch(() => {});
      setFeedback({ kind: 'success', text: '团队邀请码已更新' });
    } catch (err) {
      setFeedback({
        kind: 'error',
        text: err instanceof Error ? err.message : '重置邀请码失败',
      });
    } finally {
      setResettingCode(false);
    }
  };

  const handleJoinByCode = async () => {
    const clean = joinCodeInput.trim();
    if (!clean || joiningTeam) return;
    setJoiningTeam(true);
    setFeedback(null);
    try {
      const joined = await joinTeamByCodeApi(clean);
      await loadTeams().catch(() => {});
      if (joined?.id) {
        setActiveTeamId(joined.id);
      }
      enterWorkspace({ space: 'team', folder: null });
      onChanged?.();
      useRuntimeStore
        .getState()
        .showToast(`已加入团队「${joined?.name || '新团队'}」`, 'success');
      onClose();
    } catch (err) {
      setFeedback({
        kind: 'error',
        text: err instanceof Error ? err.message : '邀请码无效或加入团队失败',
      });
    } finally {
      setJoiningTeam(false);
    }
  };

  const modeOptions = resolvedTeam
    ? ([
        {
          value: 'manage' as const,
          label: '团队成员与邀请',
          icon: <Users className="h-3.5 w-3.5" />,
        },
        {
          value: 'join' as const,
          label: '输入邀请码加入团队',
          icon: <KeyRound className="h-3.5 w-3.5" />,
        },
      ] as const)
    : ([
        {
          value: 'join' as const,
          label: '输入邀请码加入团队',
          icon: <KeyRound className="h-3.5 w-3.5" />,
        },
      ] as const);

  return (
    <>
      <Dialog
        open={open}
        onClose={onClose}
        zIndex={LAYERS.TEAM_MODAL}
        maxWidthClass="max-w-[520px]"
        disableClose={joiningTeam || inviting || Boolean(removingUserId) || resettingCode}
        title={
          effectiveMode === 'manage' && resolvedTeam
            ? `团队成员与邀请 · ${resolvedTeam.name}`
            : '输入邀请码加入团队'
        }
        subtitle={
          effectiveMode === 'manage'
            ? '团队成员默认可浏览团队项目与画布，编辑他人作品可随时申请或直接授权'
            : '输入协作者分享的团队邀请码（如 inv_xxx），加入后立即进入团队工作空间'
        }
        bodyClassName="px-6 py-5 space-y-4"
        footer={
          effectiveMode === 'join' ? (
            <>
              <Button variant="ghost" disabled={joiningTeam} onClick={onClose}>
                取消
              </Button>
              <Button
                variant="primary"
                loading={joiningTeam}
                disabled={!joinCodeInput.trim()}
                onClick={() => void handleJoinByCode()}
              >
                加入团队
              </Button>
            </>
          ) : undefined
        }
      >
        {modeOptions.length > 1 && (
          <SegmentedControl<'manage' | 'join'>
            fullWidth
            value={effectiveMode}
            onChange={(next) => {
              if (next === 'manage' && !resolvedTeam) return;
              setMode(next);
              setFeedback(null);
            }}
            options={modeOptions}
          />
        )}

      {feedback && (
        <div
          role="status"
          className={`rounded-[8px] border px-3 py-2 text-[12px] font-medium ${
            feedback.kind === 'success'
              ? 'border-ok/25 bg-ok/12 text-ok'
              : 'border-danger/25 bg-danger/12 text-danger'
          }`}
        >
          {feedback.text}
        </div>
      )}

      {effectiveMode === 'manage' && resolvedTeam ? (
        <div className="space-y-4">
          {/* Owner Invite & Invite Code Controls */}
          {isTeamOwner && (
            <div className="space-y-3 rounded-[12px] border border-line bg-panel p-3.5">
              <div>
                <label
                  htmlFor={inviteMemberInputId}
                  className="mb-1.5 block text-[12px] font-medium text-fg-muted"
                >
                  通过用户名 / 邮箱邀请成员
                </label>
                <div className="flex items-center gap-2">
                  <Input
                    id={inviteMemberInputId}
                    type="text"
                    value={inviteIdentifier}
                    onChange={(e) => setInviteIdentifier(e.target.value)}
                    onKeyDown={(e) => {
                      if (e.key === 'Enter' && !e.nativeEvent.isComposing) {
                        e.preventDefault();
                        void handleAddMember();
                      }
                    }}
                    placeholder="输入对方的用户名或注册邮箱…"
                    className="flex-1"
                  />
                  <Button
                    variant="primary"
                    size="md"
                    loading={inviting}
                    disabled={!inviteIdentifier.trim()}
                    icon={<UserPlus className="h-3.5 w-3.5" />}
                    onClick={() => void handleAddMember()}
                  >
                    邀请加入
                  </Button>
                </div>
              </div>

              {/* Invite Code Copy & Reset Box */}
              <div className="border-t border-line pt-3">
                <div className="mb-1.5 flex items-center justify-between">
                  <span className="text-[12px] font-medium text-fg-muted">团队邀请码</span>
                  <Button
                    variant="ghost"
                    size="sm"
                    loading={resettingCode}
                    icon={<RefreshCw className="h-3 w-3" />}
                    onClick={() => setPendingConfirm({ kind: 'reset_code' })}
                  >
                    重置
                  </Button>
                </div>

                <div className="flex items-center justify-between gap-2 rounded-[8px] border border-line bg-control py-1 pr-1 pl-3">
                  <span className="truncate font-mono text-[12px] font-medium text-fg select-all tabular-nums">
                    {inviteCode || '点击右上角「重置」生成邀请码'}
                  </span>
                  <Button
                    variant="secondary"
                    size="sm"
                    disabled={!inviteCode}
                    icon={
                      copiedCode ? (
                        <Check className="h-3.5 w-3.5 text-ok" />
                      ) : (
                        <Copy className="h-3.5 w-3.5" />
                      )
                    }
                    onClick={() => void handleCopyInviteCode()}
                    className="bg-panel"
                  >
                    {copiedCode ? '已复制' : '复制邀请码'}
                  </Button>
                </div>
              </div>
            </div>
          )}

          {/* Members List */}
          <div>
            <div className="mb-2 flex items-center justify-between">
              <span className="text-[12px] font-medium text-fg-muted">全部成员</span>
              <Badge tone="neutral">
                {members.length || resolvedTeam.member_count || 1}
              </Badge>
            </div>

            {loadingMembers && members.length === 0 ? (
              <div className="space-y-1.5">
                <Skeleton className="h-[52px] w-full rounded-[10px]" />
                <Skeleton className="h-[52px] w-full rounded-[10px]" />
                <Skeleton className="h-[52px] w-full rounded-[10px]" />
              </div>
            ) : (
              <div className="space-y-1.5">
                {members.map((m) => {
                  const isOwnerMember =
                    m.role === 'owner' || m.user_id === resolvedTeam.owner_id;
                  const isMe = m.user_id === currentUser?.id;
                  const busy = removingUserId === m.user_id;

                  return (
                    <div
                      key={m.user_id}
                      className="flex items-center justify-between gap-3 rounded-[10px] border border-line bg-panel px-3 py-2.5"
                    >
                      <div className="flex min-w-0 items-center gap-2.5">
                        <Avatar
                          src={isMe ? (currentUser?.avatar_url ?? m.avatar_url) : m.avatar_url}
                          name={m.nickname || m.username}
                          seed={m.user_id || m.username}
                          size={32}
                        />
                        <div className="min-w-0">
                          <div className="flex items-center gap-1.5">
                            <span className="truncate text-[13px] font-medium text-fg">
                              {m.nickname || m.username}
                              {isMe ? ' (你)' : ''}
                            </span>
                            <Badge tone={isOwnerMember ? 'accent' : 'neutral'}>
                              {isOwnerMember ? '创建者' : '成员'}
                            </Badge>
                          </div>
                          <div className="truncate text-[12px] text-fg-faint">
                            @{m.username}
                            {m.email ? ` · ${m.email}` : ''}
                          </div>
                        </div>
                      </div>

                      {isTeamOwner && !isOwnerMember && (
                        <Button
                          variant="ghost"
                          size="sm"
                          loading={busy}
                          icon={<UserMinus className="h-3.5 w-3.5" />}
                          onClick={() => setPendingConfirm({ kind: 'remove_member', member: m })}
                          className="hover:bg-danger/12 hover:text-danger"
                        >
                          移出
                        </Button>
                      )}

                      {!isTeamOwner && isMe && !isOwnerMember && (
                        <Button
                          variant="ghost"
                          size="sm"
                          loading={busy}
                          icon={<LogOut className="h-3.5 w-3.5" />}
                          onClick={() => setPendingConfirm({ kind: 'leave_team', member: m })}
                          className="text-danger hover:bg-danger/12 hover:text-danger"
                        >
                          退出该团队
                        </Button>
                      )}
                    </div>
                  );
                })}
              </div>
            )}
          </div>
        </div>
      ) : (
        /* Join Team by Invite Code Mode */
        <div className="space-y-2 py-1">
          <label
            htmlFor={joinCodeInputId}
            className="block text-[12px] font-medium text-fg-muted"
          >
            团队邀请码
          </label>
          <Input
            id={joinCodeInputId}
            type="text"
            autoFocus
            value={joinCodeInput}
            onChange={(e) => setJoinCodeInput(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === 'Enter' && !e.nativeEvent.isComposing) {
                e.preventDefault();
                void handleJoinByCode();
              }
            }}
            placeholder="输入邀请码，例如 inv_xxxxxxxx…"
            className="h-10 font-mono placeholder:font-sans"
          />
          <p className="text-[12px] text-fg-faint">
            加入成功后将自动切换至该团队工作空间。
          </p>
        </div>
      )}
      </Dialog>

      <ConfirmDialogModal
        open={Boolean(pendingConfirm)}
        danger={pendingConfirm?.kind !== 'reset_code'}
        title={
          pendingConfirm?.kind === 'reset_code'
            ? '重置团队邀请码'
            : pendingConfirm?.kind === 'leave_team'
              ? '退出团队'
              : '移出团队成员'
        }
        description={
          pendingConfirm?.kind === 'reset_code'
            ? `确定要重置团队「${resolvedTeam?.name ?? ''}」的邀请码吗？重置后旧邀请码将立即失效，已加入的成员不受影响。`
            : pendingConfirm?.kind === 'leave_team'
              ? `确定要退出团队「${resolvedTeam?.name ?? ''}」吗？退出后你将无法继续访问该团队空间内的项目与画布。`
              : `确定要将「${pendingConfirm?.member.nickname || pendingConfirm?.member.username || ''}」移出团队「${resolvedTeam?.name ?? ''}」吗？移出后对方将无法访问该团队空间。`
        }
        confirmLabel={
          pendingConfirm?.kind === 'reset_code'
            ? '确认重置'
            : pendingConfirm?.kind === 'leave_team'
              ? '确认退出'
              : '确认移出'
        }
        cancelLabel="取消"
        onCancel={() => setPendingConfirm(null)}
        onConfirm={() => {
          const target = pendingConfirm;
          setPendingConfirm(null);
          if (!target) return;
          if (target.kind === 'reset_code') {
            void handleResetInviteCode();
          } else if (target.kind === 'remove_member') {
            void handleRemoveOrLeave(target.member, false);
          } else {
            void handleRemoveOrLeave(target.member, true);
          }
        }}
      />
    </>
  );
}
