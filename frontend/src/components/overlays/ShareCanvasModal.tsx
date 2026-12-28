import { canTransferCanvas } from '@/lib/canvasTransfer';
import { useAuthStore } from '@/store/useAuthStore';
import { useEffect, useMemo, useState } from 'react';
import { Check, Copy, Globe, Link2, Users } from 'lucide-react';
import { batchCanvasesApi, disableCanvasShareApi, enableCanvasShareApi } from '@/api';
import { ConfirmDialogModal } from '@/components/common/ConfirmDialogModal';
import { MediaThumbPreview } from '@/components/common/MediaThumbPreview';
import { Badge, Button, Dialog, SegmentedControl, Switch } from '@/components/ui';
import { getCanvasCoverGradient } from '@/lib/formatTime';
import { LAYERS } from '@/lib/layers';
import { getCanvasEpoch, getCanvasSessionGeneration } from '@/store/canvasSession';
import { runWithoutTemporalHistory, useCanvasStore } from '@/store/useCanvasStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import { useTeamStore } from '@/store/useTeamStore';
import type { LumenNode, SpaceType } from '@/types/canvas';

const EMPTY_NODES: LumenNode[] = [];

type ShareScope = 'share_ro' | 'node' | 'thread';

export function ShareCanvasModal() {
  const open = useRuntimeStore((s) => s.shareModalOpen);
  const setOpen = useRuntimeStore((s) => s.setShareModalOpen);
  const showToast = useRuntimeStore((s) => s.showToast);

  const activeCanvasId = useCanvasStore((s) => s.activeCanvasId);
  const activeSpaceType = useCanvasStore((s) => s.activeSpaceType);
  const activeCanvasAccessRole = useCanvasStore((s) => s.activeCanvasAccessRole);
  const canvasSettings = useCanvasStore((s) => s.canvasSettings);
  const activeThreadId = useCanvasStore((s) => s.activeThreadId);
  const activeCanvas = useCanvasStore((s) =>
    s.canvases.find((c) => c.id === s.activeCanvasId),
  );
  const nodes = useCanvasStore((s) => (open ? s.nodes : EMPTY_NODES));
  const openCanvasInWorkspace = useCanvasStore((s) => s.openCanvasInWorkspace);

  const activeTeamId = useTeamStore((s) => s.activeTeamId);
  const teams = useTeamStore((s) => s.teams);
  const loadTeams = useTeamStore((s) => s.loadTeams);
  const effectiveTeamId =
    activeTeamId || teams.find((t) => t.is_default)?.id || teams[0]?.id || '';

  const isOwner = activeCanvasAccessRole === 'owner';
  const activeOwnerId = useCanvasStore((s) => s.activeCanvasOwnerId);
  const userId = useAuthStore((s) => s.user?.id);
  const canTransfer = isOwner && canTransferCanvas(activeSpaceType, activeOwnerId ?? activeCanvas?.owner_id, userId);
  const isPublicShared = Boolean(canvasSettings.shared_public);
  const canUsePublicShare = isOwner || isPublicShared;

  const [scope, setScope] = useState<ShareScope>('share_ro');
  const [copied, setCopied] = useState(false);
  const [togglingPublicShare, setTogglingPublicShare] = useState(false);
  const [movedToast, setMovedToast] = useState(false);
  const [move, setMove] = useState<{ id: string; title: string; team: string; space: SpaceType } | null>(null);
  const team = teams.find((t) => t.id === effectiveTeamId);
  const moveReady = Boolean(move?.title.trim() && team && canTransfer && move.team === team.id &&
    move.id === activeCanvasId && move.title === activeCanvas?.title && move.space === activeSpaceType);
  const [movingSpace, setMovingSpace] = useState(false);

  useEffect(() => {
    setMove(null);
    setTogglingPublicShare(false);
    setMovingSpace(false);
    setMovedToast(false);
    setCopied(false);
  }, [activeCanvasId]);

  useEffect(() => {
    if (!open) {
      setMove(null);
      return;
    }
    setCopied(false);
    if (!canUsePublicShare) {
      setScope((prev) => (prev === 'share_ro' ? 'thread' : prev));
    } else {
      setScope('share_ro');
    }
  }, [open, canUsePublicShare]);

  useEffect(() => {
    if (!open || teams.length > 0) return;
    void loadTeams().catch((err) => {
      if (isOwner) {
        useRuntimeStore
          .getState()
          .showToast(err instanceof Error ? err.message : '加载团队列表失败', 'warning');
      }
    });
  }, [open, teams.length, loadTeams, isOwner]);

  const effectiveScope: ShareScope =
    !canUsePublicShare && scope === 'share_ro' ? 'thread' : scope;

  const firstMediaThumb = useMemo(() => {
    if (activeCanvas?.cover_url) return activeCanvas.cover_url;
    for (const n of nodes) {
      if (n.type === 'mediaNode' && !n.hidden) {
        const u = n.data.output?.thumbnail_url || n.data.output?.url;
        if (u && (n.data.modality === 'image' || n.data.modality === 'video')) {
          return u;
        }
      }
    }
    return '';
  }, [activeCanvas?.cover_url, nodes]);

  const visibleNodeCount = useMemo(
    () => nodes.filter((n) => !n.hidden && n.type === 'mediaNode').length,
    [nodes],
  );

  const canvasTitle = activeCanvas?.title || '未命名画布';

  const selectedNode = nodes.find((n) => n.selected);
  const originPrefix =
    typeof window !== 'undefined' ? `${window.location.origin}${window.location.pathname}` : '';
  const shareUrl =
    effectiveScope === 'share_ro'
      ? `${originPrefix}#share/${activeCanvasId}`
      : effectiveScope === 'node' && selectedNode
        ? `${originPrefix}#canvas/${activeCanvasId}?node=${selectedNode.id}`
        : activeThreadId
          ? `${originPrefix}#canvas/${activeCanvasId}?thread=${activeThreadId}`
          : `${originPrefix}#canvas/${activeCanvasId}`;

  const scopeHint =
    effectiveScope === 'node'
      ? selectedNode
        ? `生成直接定位到当前已选节点「${selectedNode.data.title || '未命名节点'}」的协作链接。`
        : '请先在画布中选中一个节点，未选中时默认定位至当前对话视图。'
      : null;

  const captureCanvas = () => {
    const epoch = getCanvasEpoch();
    const session = getCanvasSessionGeneration();
    return () => getCanvasSessionGeneration() === session && getCanvasEpoch() === epoch &&
      useCanvasStore.getState().activeCanvasId === activeCanvasId;
  };

  const handleTogglePublicShare = async (next: boolean) => {
    if (!activeCanvasId || !isOwner || togglingPublicShare) return;
    const isCurrent = captureCanvas();
    setTogglingPublicShare(true);
    setCopied(false);
    try {
      if (next) {
        await enableCanvasShareApi(activeCanvasId);
      } else {
        await disableCanvasShareApi(activeCanvasId);
      }
      if (!isCurrent()) return;
      runWithoutTemporalHistory(() => {
        useCanvasStore.setState((s) => ({
          canvasSettings: { ...s.canvasSettings, shared_public: next },
          canvases: s.canvases.map((c) =>
            c.id === activeCanvasId
              ? { ...c, settings: { ...c.settings, shared_public: next } }
              : c,
          ),
        }));
      });
      showToast(
        next ? '已开启公开只读分享链接' : '已关闭公开只读分享链接',
        next ? 'success' : 'info',
      );
    } catch (err) {
      if (!isCurrent()) return;
      showToast(
        err instanceof Error
          ? err.message
          : next
            ? '开启公开分享链接失败'
            : '关闭公开分享链接失败',
        'warning',
      );
    } finally {
      if (isCurrent()) setTogglingPublicShare(false);
    }
  };

  const handleCopy = async () => {
    if (!activeCanvasId) return;
    if (effectiveScope === 'share_ro') {
      if (!canUsePublicShare) {
        showToast('仅画布创建者可开启公开外部分享链接', 'warning');
        return;
      }
      if (!isPublicShared) {
        showToast('开启上方公开分享开关后即可复制外部分享链接', 'warning');
        return;
      }
    }
    try {
      await navigator.clipboard.writeText(shareUrl);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1800);
    } catch {
      showToast(`无法自动复制，请手动复制：${shareUrl}`, 'warning');
    }
  };

  const handleToggleTeamSpace = async () => {
    if (!activeCanvasId || movingSpace || !moveReady || !move) return;
    const nextSpace: SpaceType = activeSpaceType === 'personal' ? 'team' : 'personal';
    if (nextSpace === 'team' && !effectiveTeamId) {
      useRuntimeStore
        .getState()
        .showToast('当前尚未加入或创建团队，无法转移至团队空间', 'warning');
      return;
    }
    const isCurrent = captureCanvas();
    setMovingSpace(true);
    try {
      await batchCanvasesApi({
        canvas_ids: [activeCanvasId],
        action: 'move_to_space',
        target_space_type: nextSpace,
        target_team_id: nextSpace === 'team' ? effectiveTeamId : null,
        expected_titles: { [activeCanvasId]: move.title },
        source_team_id: activeSpaceType === 'team' ? move.team : null,
      });
      if (!isCurrent()) return;
      await openCanvasInWorkspace(activeCanvasId);
      if (useCanvasStore.getState().activeCanvasId !== activeCanvasId) return;
      setMovedToast(true);
      window.setTimeout(() => setMovedToast(false), 1800);
    } catch (err) {
      if (!isCurrent()) return;
      useRuntimeStore
        .getState()
        .showToast(err instanceof Error ? err.message : '转移画布空间失败', 'warning');
    } finally {
      if (useCanvasStore.getState().activeCanvasId === activeCanvasId) setMovingSpace(false);
    }
  };

  const scopeOptions = canUsePublicShare
    ? ([
        { value: 'share_ro', label: '只读与克隆链接' },
        { value: 'node', label: '选中结果' },
        { value: 'thread', label: '当前对话' },
      ] as const)
    : ([
        { value: 'node', label: '选中结果' },
        { value: 'thread', label: '当前对话' },
      ] as const);

  return (
    <>
      <Dialog
        open={open}
        onClose={() => {
          if (!movingSpace && !togglingPublicShare) setOpen(false);
        }}
        disableClose={movingSpace || togglingPublicShare}
        zIndex={LAYERS.MODAL}
        maxWidthClass="max-w-[480px]"
        title="分享、克隆与团队协作"
      >
        <div className="space-y-4">
          {/* Canvas Preview Card */}
          <div className="flex items-center gap-3 rounded-[12px] border border-line bg-panel p-3">
            <div
              style={
                firstMediaThumb
                  ? undefined
                  : { background: getCanvasCoverGradient(activeCanvasId || 'lumen') }
              }
              className="h-14 w-[88px] shrink-0 overflow-hidden rounded-[8px] border border-line"
            >
              {firstMediaThumb && (
                <MediaThumbPreview
                  url={firstMediaThumb}
                  alt={canvasTitle}
                  className="h-full w-full object-cover"
                />
              )}
            </div>

            <div className="min-w-0 flex-1">
              <div className="truncate text-[14px] font-semibold text-fg">{canvasTitle}</div>
              <div className="mt-1.5 flex flex-wrap items-center gap-1.5">
                <Badge tone="neutral">{visibleNodeCount} 节点</Badge>
                {isPublicShared ? (
                  <Badge tone="ok">公开只读已开启</Badge>
                ) : (
                  <Badge tone="neutral">
                    {activeSpaceType === 'team' ? '团队共享空间' : '个人私密空间'}
                  </Badge>
                )}
              </div>
            </div>
          </div>

          {/* Share Visibility SegmentedControl */}
          <SegmentedControl<ShareScope>
            fullWidth
            size="md"
            value={effectiveScope}
            onChange={(next) => {
              setCopied(false);
              setScope(next);
            }}
            options={scopeOptions}
          />

          {!canUsePublicShare && (
            <p className="text-[12px] text-warn">仅画布创建者可开启公开外部分享链接</p>
          )}

          {scopeHint && (
            <p className="text-[12px] leading-relaxed text-fg-muted">{scopeHint}</p>
          )}

          {/* Explicit Public Share Toggle (Owner Only in share_ro scope) */}
          {effectiveScope === 'share_ro' && isOwner && (
            <div className="flex items-center justify-between gap-3 rounded-[12px] border border-line bg-panel p-3.5">
              <div className="flex min-w-0 items-start gap-3">
                <span className="mt-0.5 flex h-8 w-8 shrink-0 items-center justify-center rounded-[8px] border border-line bg-control text-fg-muted">
                  <Globe className="h-4 w-4" />
                </span>
                <div className="min-w-0">
                  <div className="text-[13px] font-semibold text-fg">开启公开只读分享</div>
                  <p className="mt-0.5 text-[12px] leading-relaxed text-fg-muted">
                    {isPublicShared
                      ? '已开启：外部访客凭链接可只读浏览画布或克隆副本，关闭后立即失效。'
                      : '当前为私密状态：外部访客无法通过链接访问，需手动开启才会公开。'}
                  </p>
                </div>
              </div>
              <Switch
                checked={isPublicShared}
                disabled={togglingPublicShare}
                onChange={(next) => void handleTogglePublicShare(next)}
                ariaLabel="开启公开只读分享"
              />
            </div>
          )}

          {/* Monospace URL Copy Box */}
          <div className="space-y-1.5">
            <div className="flex items-center gap-2 rounded-[10px] border border-line bg-control py-1.5 pr-1.5 pl-3">
              <Link2 className="h-3.5 w-3.5 shrink-0 text-fg-faint" />
              <span className="flex-1 truncate font-mono text-[12px] text-fg-muted">
                {shareUrl}
              </span>
              <Button
                variant="primary"
                size="sm"
                disabled={(effectiveScope === 'share_ro' && !isPublicShared) || togglingPublicShare}
                icon={
                  copied ? <Check className="h-3.5 w-3.5" /> : <Copy className="h-3.5 w-3.5" />
                }
                onClick={() => void handleCopy()}
              >
                {copied ? '已复制链接' : '复制分享链接'}
              </Button>
            </div>
            {effectiveScope === 'share_ro' && !isPublicShared && (
              <p className="px-0.5 text-[11.5px] text-fg-faint">
                开启上方公开分享开关后即可复制外部分享链接
              </p>
            )}
          </div>

          {/* Team Transfer Card */}
          {canTransfer && (
            <div className="flex items-center justify-between gap-3 rounded-[12px] border border-line bg-panel p-3.5">
              <div className="flex min-w-0 items-center gap-3">
                <span className="flex h-9 w-9 shrink-0 items-center justify-center rounded-[8px] border border-line bg-control text-fg-muted">
                  <Users className="h-4 w-4" />
                </span>
                <div className="min-w-0">
                  <div className="truncate text-[13px] font-semibold text-fg">
                    {activeSpaceType === 'personal'
                      ? '移动到团队空间协作'
                      : '当前位于团队共享空间'}
                  </div>
                </div>
              </div>
              <Button
                variant="secondary"
                size="sm"
                disabled={!team || !activeCanvas?.title.trim() || movingSpace}
                title={
                  activeSpaceType === 'personal' && !effectiveTeamId
                    ? '加入或创建团队后可转移至团队空间'
                    : undefined
                }
                onClick={() => activeCanvasId && activeCanvas && setMove({
                  id: activeCanvasId, title: activeCanvas.title, space: activeSpaceType, team: effectiveTeamId,
                })}
              >
                {movedToast
                  ? '已更新'
                  : activeSpaceType === 'personal'
                    ? '移至团队'
                    : '移回个人'}
              </Button>
            </div>
          )}
        </div>
      </Dialog>

      <ConfirmDialogModal
        open={Boolean(move)}
        confirmDisabled={!moveReady}
        danger={false}
        loading={movingSpace}
        confirmLabel="确认转移"
        title={activeSpaceType === 'personal' ? '转移至团队空间' : '转移至个人空间'}
        description={
          !moveReady ? '画布或团队信息已变化，请刷新后重新选择。' : activeSpaceType === 'personal'
            ? `确定要将画布「${move?.title}」转移至团队空间「${team?.name}」吗？转移后画布将移出当前个人项目，团队成员可查看，未获编辑权限的成员需申请并获批准后才能编辑。`
            : `确定要将画布「${move?.title}」转移至个人空间吗？转移后其他团队成员将无法继续访问该画布。`
        }
        onCancel={() => {
          if (!movingSpace) setMove(null);
        }}
        onConfirm={() => {
          if (movingSpace) return;
          void handleToggleTeamSpace().finally(() => {
            setMove(null);
          });
        }}
      />
    </>
  );
}
