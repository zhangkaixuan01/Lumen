import { useEffect, useMemo, useState } from 'react';
import { Check, Copy, Link2, Users } from 'lucide-react';
import { batchCanvasesApi, enableCanvasShareApi } from '@/api';
import { ConfirmDialogModal } from '@/components/common/ConfirmDialogModal';
import { MediaThumbPreview } from '@/components/common/MediaThumbPreview';
import { Badge, Button, Dialog, SegmentedControl } from '@/components/ui';
import { getCanvasCoverGradient } from '@/lib/formatTime';
import { LAYERS } from '@/lib/layers';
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
  const isPublicShared = Boolean(canvasSettings.shared_public);
  const canUsePublicShare = isOwner || isPublicShared;

  const [scope, setScope] = useState<ShareScope>('share_ro');
  const [copied, setCopied] = useState(false);
  const [movedToast, setMovedToast] = useState(false);
  const [confirmMoveSpaceOpen, setConfirmMoveSpaceOpen] = useState(false);
  const [movingSpace, setMovingSpace] = useState(false);

  useEffect(() => {
    if (!open) {
      setConfirmMoveSpaceOpen(false);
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
    effectiveScope === 'share_ro'
      ? '收到链接的人可以只读浏览整张画布、点击「解读创作思路」，或一键克隆副本到自己的空间继续创作。'
      : effectiveScope === 'node'
        ? selectedNode
          ? `生成直接定位到当前已选节点「${selectedNode.data.title || '未命名节点'}」的协作链接。`
          : '请先在画布中选中一个节点，未选中时默认定位至当前对话视图。'
        : '分享当前对话线程深链，协作者打开后将直接进入该会话上下文。';

  const handleCopy = async () => {
    if (!activeCanvasId) return;
    if (effectiveScope === 'share_ro') {
      if (!canUsePublicShare) {
        showToast('仅画布创建者可开启公开外部分享链接', 'warning');
        return;
      }
      if (isOwner) {
        try {
          await enableCanvasShareApi(activeCanvasId);
          runWithoutTemporalHistory(() => {
            useCanvasStore.setState((s) => ({
              canvasSettings: { ...s.canvasSettings, shared_public: true },
              canvases: s.canvases.map((c) =>
                c.id === activeCanvasId
                  ? { ...c, settings: { ...c.settings, shared_public: true } }
                  : c,
              ),
            }));
          });
        } catch (err) {
          useRuntimeStore
            .getState()
            .showToast(err instanceof Error ? err.message : '开启分享链接失败', 'warning');
          return;
        }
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
    if (!activeCanvasId || movingSpace) return;
    const nextSpace: SpaceType = activeSpaceType === 'personal' ? 'team' : 'personal';
    if (nextSpace === 'team' && !effectiveTeamId) {
      useRuntimeStore
        .getState()
        .showToast('当前尚未加入或创建团队，无法转移至团队空间', 'warning');
      return;
    }
    setMovingSpace(true);
    try {
      await batchCanvasesApi({
        canvas_ids: [activeCanvasId],
        action: 'move_to_space',
        target_space_type: nextSpace,
        target_team_id: nextSpace === 'team' ? effectiveTeamId : null,
      });
      await openCanvasInWorkspace(activeCanvasId);
      setMovedToast(true);
      window.setTimeout(() => setMovedToast(false), 1800);
    } catch (err) {
      useRuntimeStore
        .getState()
        .showToast(err instanceof Error ? err.message : '转移画布空间失败', 'warning');
    } finally {
      setMovingSpace(false);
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
          if (!movingSpace) setOpen(false);
        }}
        disableClose={movingSpace}
        zIndex={LAYERS.MODAL}
        maxWidthClass="max-w-[460px]"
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

          <p className="text-[12px] leading-relaxed text-fg-muted">{scopeHint}</p>

          {/* Monospace URL Copy Box */}
          <div className="flex items-center gap-2 rounded-[10px] border border-line bg-control py-1.5 pr-1.5 pl-3">
            <Link2 className="h-3.5 w-3.5 shrink-0 text-fg-faint" />
            <span className="flex-1 truncate font-mono text-[12px] text-fg-muted">
              {shareUrl}
            </span>
            <Button
              variant="primary"
              size="sm"
              icon={copied ? <Check className="h-3.5 w-3.5" /> : <Copy className="h-3.5 w-3.5" />}
              onClick={() => void handleCopy()}
            >
              {copied
                ? effectiveScope === 'share_ro' && isOwner
                  ? '已开启并复制'
                  : '已复制链接'
                : '复制分享链接'}
            </Button>
          </div>

          {/* Team Transfer Card */}
          {activeCanvasAccessRole === 'owner' && (
            <div className="flex items-center justify-between gap-3 rounded-[12px] border border-line bg-panel p-3.5">
              <div className="flex min-w-0 items-center gap-3">
                <span className="flex h-9 w-9 shrink-0 items-center justify-center rounded-[8px] border border-line bg-control text-fg-muted">
                  <Users className="h-4 w-4" />
                </span>
                <div className="min-w-0">
                  <div className="text-[13px] font-semibold text-fg">
                    {activeSpaceType === 'personal'
                      ? '移动到团队空间协作'
                      : '当前位于团队共享空间'}
                  </div>
                  <div className="mt-0.5 truncate text-[12px] text-fg-muted">
                    {activeSpaceType === 'personal'
                      ? '让团队成员同时打开、编辑并跟随彼此视角'
                      : '移回个人后，其他团队成员将无法继续访问'}
                  </div>
                </div>
              </div>
              <Button
                variant="secondary"
                size="sm"
                disabled={(activeSpaceType === 'personal' && !effectiveTeamId) || movingSpace}
                title={
                  activeSpaceType === 'personal' && !effectiveTeamId
                    ? '加入或创建团队后可转移至团队空间'
                    : undefined
                }
                onClick={() => setConfirmMoveSpaceOpen(true)}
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
        open={confirmMoveSpaceOpen}
        danger={false}
        loading={movingSpace}
        confirmLabel="确认转移"
        title={activeSpaceType === 'personal' ? '转移至团队空间' : '转移至个人空间'}
        description={
          activeSpaceType === 'personal'
            ? '确定要将当前画布转移至团队空间吗？转移后画布将移出当前个人项目，并对团队成员共享可见。'
            : '确定要将当前画布转移至个人空间吗？转移后其他团队成员将无法继续访问该画布。'
        }
        onCancel={() => {
          if (!movingSpace) setConfirmMoveSpaceOpen(false);
        }}
        onConfirm={() => {
          if (movingSpace) return;
          void handleToggleTeamSpace().finally(() => {
            setConfirmMoveSpaceOpen(false);
          });
        }}
      />
    </>
  );
}
