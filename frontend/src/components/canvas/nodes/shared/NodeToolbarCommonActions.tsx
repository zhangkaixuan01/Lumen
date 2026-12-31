import { NodeTargetLabel } from './NodeTargetLabel';
import { shortcut } from '@/lib/canvasShortcuts';
import type { ReactNode, RefObject } from 'react';
import { createPortal } from 'react-dom';
import {
  ArrowUp,
  BookmarkPlus,
  Check,
  Copy,
  Download,
  ExternalLink,
  FolderPlus,
  Loader2,
  Lock,
  Maximize2,
  MessageSquare,
  MessageSquarePlus,
  Mic,
  RotateCcw,
  Sparkles,
  Trash2,
  Unlock,
  Upload,
} from 'lucide-react';
import { TopBarIconBtn } from '@/components/canvas/nodes/shared/NodePinColorMenu';
import { useEscapeLayer } from '@/hooks/useEscapeLayer';
import { LAYERS } from '@/lib/layers';
import { useAuthStore } from '@/store/useAuthStore';
import { useCanvasStore } from '@/store/useCanvasStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';

export function NodeEmptyUploadPill({ onUploadClick }: { onUploadClick: () => void }) {
  return (
    <div className="flex items-center gap-2">
      <button
        type="button"
        onClick={onUploadClick}
        className="nodrag inline-flex h-7.5 items-center gap-1.5 rounded-full border border-line-strong/80 bg-panel px-3 text-[12px] font-medium text-fg-muted shadow-lm-sm transition-colors hover:border-fg/20 hover:bg-control/75 hover:text-fg cursor-pointer"
      >
        <Upload className="h-3.5 w-3.5" strokeWidth={1.75} />
        <span>上传本地文件</span>
      </button>
    </div>
  );
}

export function NodeToolbarCommonActions({
  savedFlag,
  onSaveAsset,
  onDownload,
  downloadLabel,
  onFullscreen,
  fullscreenLabel = '全屏查看',
}: {
  savedFlag: boolean;
  onSaveAsset: () => void;
  onDownload?: () => void;
  downloadLabel?: string;
  onFullscreen: () => void;
  fullscreenLabel?: string;
}) {
  const isAuthenticated = useAuthStore((s) => Boolean(s.token && s.user));
  const currentView = useCanvasStore((s) => s.currentView);
  const canSaveAsset = isAuthenticated && currentView !== 'shared';

  return (
    <>
      {canSaveAsset && (
        <TopBarIconBtn
          label={savedFlag ? '已保存' : '保存到素材库'}
          active={savedFlag}
          onClick={onSaveAsset}
        >
          {savedFlag ? (
            <Check className="h-3.5 w-3.5 text-ok" strokeWidth={1.75} />
          ) : (
            <FolderPlus className="h-3.5 w-3.5" strokeWidth={1.75} />
          )}
        </TopBarIconBtn>
      )}

      {onDownload && downloadLabel && (
        <TopBarIconBtn label={downloadLabel} onClick={onDownload}>
          <Download className="h-3.5 w-3.5" strokeWidth={1.75} />
        </TopBarIconBtn>
      )}

      <TopBarIconBtn label={fullscreenLabel} onClick={onFullscreen}>
        <Maximize2 className="h-3.5 w-3.5" strokeWidth={1.75} />
      </TopBarIconBtn>
    </>
  );
}

export function NodeComposerVoiceSendControls({
  dictating,
  onToggleDictation,
  isBusy,
  hasPrompt,
  sendTitle,
  onSend,
  sendDisabled = false,
  polishing = false,
  polishDisabled = false,
  onPolish,
  canUndoPolish = false,
  onUndoPolish,
}: {
  dictating: boolean;
  onToggleDictation: () => void;
  isBusy: boolean;
  hasPrompt: boolean;
  sendTitle: string;
  onSend: () => void;
  sendDisabled?: boolean;
  polishing?: boolean;
  polishDisabled?: boolean;
  onPolish?: () => void;
  canUndoPolish?: boolean;
  onUndoPolish?: () => void;
}) {
  const isPolishDisabled = !hasPrompt || isBusy || polishing || polishDisabled;
  return (
    <div className="flex items-center gap-1">
      {canUndoPolish && onUndoPolish && !polishing && !isBusy && (
        <button
          type="button"
          onMouseDown={(e) => e.preventDefault()}
          onClick={onUndoPolish}
          title="撤回润色，恢复原提示词"
          className="inline-flex h-7 items-center gap-1 rounded-full border border-line bg-control px-2.5 text-[11px] font-medium text-fg-muted transition-colors hover:border-line-strong hover:text-fg cursor-pointer"
        >
          <RotateCcw className="h-3 w-3" strokeWidth={1.75} />
          <span>撤回</span>
        </button>
      )}

      {onPolish && (
        <button
          type="button"
          disabled={isPolishDisabled}
          onMouseDown={(e) => e.preventDefault()}
          onClick={onPolish}
          title="AI 润色提示词"
          className={`flex h-7 w-7 items-center justify-center rounded-full transition-colors cursor-pointer ${
            polishing
              ? 'bg-accent-soft text-accent'
              : !isPolishDisabled
                ? 'text-fg-muted hover:bg-control hover:text-fg'
                : 'text-fg-faint/45 cursor-not-allowed'
          }`}
        >
          {polishing ? (
            <Loader2 className="h-3.5 w-3.5 animate-spin" />
          ) : (
            <Sparkles className="h-3.5 w-3.5" strokeWidth={1.75} />
          )}
        </button>
      )}

      <button
        type="button"
        onClick={onToggleDictation}
        title={dictating ? '点击停止语音输入' : '语音输入'}
        className={`flex h-7 w-7 items-center justify-center rounded-[8px] transition-colors cursor-pointer ${
          dictating
            ? 'bg-danger/15 text-danger ring-1 ring-danger/40'
            : 'text-fg-muted hover:bg-control hover:text-fg'
        }`}
      >
        <Mic className={`h-3.5 w-3.5 ${dictating ? 'animate-pulse' : ''}`} strokeWidth={1.75} />
      </button>

      <button
        type="button"
        disabled={(!hasPrompt && !isBusy) || isBusy || polishing || sendDisabled}
        onMouseDown={(e) => e.preventDefault()}
        onClick={onSend}
        title={sendTitle}
        aria-label={sendTitle}
        className="lm-press ml-0.5 inline-flex h-8 w-8 shrink-0 items-center justify-center rounded-full bg-cta text-cta-fg shadow-lm-cta transition-all hover:bg-cta-hover disabled:pointer-events-none disabled:opacity-45 cursor-pointer"
      >
        {isBusy ? (
          <Loader2 className="h-4 w-4 animate-spin" />
        ) : (
          <ArrowUp className="h-4 w-4" strokeWidth={2} aria-hidden="true" />
        )}
      </button>
    </div>
  );
}

export function NodeContextMenuPortal({
  nodeId,
  ctxMenuRef,
  ctxMenuPos,
  onClose,
  hasContent,
  locked,
  lockedByAgent,
  onSaveAsset,
  onAddToChat,
  maxBottomReserve = 340,
  alwaysTopActions,
  customContentActions,
}: {
  nodeId: string;
  ctxMenuRef: RefObject<HTMLDivElement | null>;
  ctxMenuPos: { x: number; y: number } | null;
  onClose: () => void;
  hasContent: boolean;
  locked?: boolean;
  lockedByAgent: boolean;
  onSaveAsset: () => void;
  onAddToChat?: () => void;
  maxBottomReserve?: number;
  alwaysTopActions?: ReactNode;
  customContentActions?: ReactNode;
}) {
  const addComposerRefNodes = useRuntimeStore((s) => s.addComposerRefNodes);
  const openCommentsModal = useRuntimeStore((s) => s.openCommentsModal);
  const copyNodes = useCanvasStore((s) => s.copyNodes);
  const duplicateNode = useCanvasStore((s) => s.duplicateNode);
  const detachNodeFromGroup = useCanvasStore((s) => s.detachNodeFromGroup);
  const updateNodeData = useCanvasStore((s) => s.updateNodeData);
  const removeNodes = useCanvasStore((s) => s.removeNodes);
  const canEditActiveCanvas = useCanvasStore((s) => s.canEditActiveCanvas);
  const currentView = useCanvasStore((s) => s.currentView);
  const isWorkspaceCanvas = useCanvasStore(
    (s) => Boolean(s.activeCanvasId && s.currentView === 'canvas'),
  );
  const isAuthenticated = useAuthStore((s) => Boolean(s.token && s.user));
  const canSaveAsset = isAuthenticated && currentView !== 'shared';
  const showReviewCommentAction = isWorkspaceCanvas && isAuthenticated;

  useEscapeLayer(Boolean(ctxMenuPos), onClose, LAYERS.CONTEXT_PORTAL);

  if (!ctxMenuPos || typeof document === 'undefined') return null;

  const isInGroup = useCanvasStore
    .getState()
    .nodes.some((n) => n.type === 'groupNode' && n.data.memberNodeIds?.includes(nodeId));

  const stageRect = document.querySelector('.react-flow')?.getBoundingClientRect();
  const minLeft = stageRect ? Math.max(12, Math.round(stageRect.left + 12)) : 12;
  const maxLeft = stageRect
    ? Math.max(minLeft, Math.round(stageRect.right - 236))
    : window.innerWidth - 236;
  const clampedLeft = Math.max(minLeft, Math.min(ctxMenuPos.x, maxLeft));
  const clampedTop = Math.max(12, Math.min(ctxMenuPos.y, window.innerHeight - maxBottomReserve));

  return createPortal(
    <div
      ref={ctxMenuRef}
      style={{
        left: clampedLeft,
        top: clampedTop,
        maxHeight: `calc(100vh - ${clampedTop + 12}px)`,
        zIndex: LAYERS.CONTEXT_PORTAL,
      }}
      onPointerDown={(e) => e.stopPropagation()}
      onClick={(e) => e.stopPropagation()}
      onContextMenu={(e) => {
        e.preventDefault();
        e.stopPropagation();
      }}
      className="lumen-anim-popover-tl fixed w-[220px] overflow-y-auto rounded-[12px] border border-line-strong bg-elevated p-1.5 text-[13px] text-fg shadow-lm-lg select-none"
    >
      <NodeTargetLabel id={nodeId} />
      {alwaysTopActions && (
        <>
          {alwaysTopActions}
          <div className="mx-1.5 my-1 h-px bg-line" />
        </>
      )}
      {(canEditActiveCanvas || (hasContent && canSaveAsset)) && (
        <>
          {hasContent && canEditActiveCanvas && customContentActions && (
            <>
              {customContentActions}
              <div className="mx-1.5 my-1 h-px bg-line" />
            </>
          )}
          {canEditActiveCanvas && (
            <button
              type="button"
              onClick={() => {
                onClose();
                if (onAddToChat) {
                  onAddToChat();
                } else {
                  addComposerRefNodes([nodeId]);
                }
              }}
              className="flex w-full items-center gap-2.5 rounded-[8px] px-3 py-2 text-left font-medium transition-colors duration-100 hover:bg-control cursor-pointer"
            >
              <MessageSquare className="h-4 w-4 shrink-0 text-fg-muted" strokeWidth={1.75} />
              <span>加入 Agent 对话</span>
            </button>
          )}
          {hasContent && canSaveAsset && (
            <button
              type="button"
              onClick={onSaveAsset}
              className="flex w-full items-center gap-2.5 rounded-[8px] px-3 py-2 text-left font-medium transition-colors duration-100 hover:bg-control cursor-pointer"
            >
              <BookmarkPlus className="h-4 w-4 shrink-0 text-fg-muted" strokeWidth={1.75} />
              <span>保存到素材库</span>
            </button>
          )}
          <div className="mx-1.5 my-1 h-px bg-line" />
        </>
      )}

      {showReviewCommentAction && (
        <button
          type="button"
          onClick={() => {
            onClose();
            openCommentsModal(true, nodeId);
          }}
          className="flex w-full items-center gap-2.5 rounded-[8px] px-3 py-2 text-left font-medium transition-colors duration-100 hover:bg-control cursor-pointer"
        >
          <MessageSquarePlus className="h-4 w-4 shrink-0 text-accent" strokeWidth={1.75} />
          <span>审片批注</span>
        </button>
      )}

      <button
        type="button"
        onClick={() => {
          onClose();
          copyNodes([nodeId]);
        }}
        className="flex w-full items-center justify-between gap-2.5 rounded-[8px] px-3 py-2 text-left font-medium transition-colors duration-100 hover:bg-control cursor-pointer"
      >
        <span className="flex items-center gap-2.5">
          <Copy className="h-4 w-4 shrink-0 text-fg-muted" strokeWidth={1.75} />
          <span>复制</span>
        </span>
        <span className="font-mono text-[11px] font-normal text-fg-faint tabular-nums">
          {shortcut('Ctrl+C')}
        </span>
      </button>

      {canEditActiveCanvas && (
        <>
          <button
            type="button"
            onClick={() => {
              onClose();
              duplicateNode(nodeId);
            }}
            className="flex w-full items-center gap-2.5 rounded-[8px] px-3 py-2 text-left font-medium transition-colors duration-100 hover:bg-control cursor-pointer"
          >
            <Copy className="h-4 w-4 shrink-0 text-fg-muted" strokeWidth={1.75} />
            <span>创建副本</span>
          </button>

          {isInGroup && (
            <button
              type="button"
              onClick={() => {
                onClose();
                detachNodeFromGroup(nodeId);
              }}
              className="flex w-full items-center gap-2.5 rounded-[8px] px-3 py-2 text-left font-medium transition-colors duration-100 hover:bg-control cursor-pointer"
            >
              <ExternalLink className="h-4 w-4 shrink-0 text-fg-muted" strokeWidth={1.75} />
              <span>移出当前分组</span>
            </button>
          )}

          <div className="mx-1.5 my-1 h-px bg-line" />
          <button
            type="button"
            disabled={lockedByAgent}
            onClick={() => {
              onClose();
              updateNodeData(nodeId, { locked: !locked });
            }}
            className="flex w-full items-center gap-2.5 rounded-[8px] px-3 py-2 text-left font-medium transition-colors duration-100 hover:bg-control disabled:opacity-40 cursor-pointer"
          >
            {locked ? (
              <Unlock className="h-4 w-4 shrink-0 text-warn" strokeWidth={1.75} />
            ) : (
              <Lock className="h-4 w-4 shrink-0 text-fg-muted" strokeWidth={1.75} />
            )}
            <span>{locked ? '解锁节点' : '锁定节点'}</span>
          </button>
          <button
            type="button"
            disabled={Boolean(locked || lockedByAgent)}
            onClick={() => {
              onClose();
              removeNodes([nodeId]);
            }}
            className="flex w-full items-center gap-2.5 rounded-[8px] px-3 py-2 text-left font-medium text-danger transition-colors duration-100 hover:bg-danger/12 disabled:opacity-40 cursor-pointer"
          >
            <Trash2 className="h-4 w-4 shrink-0" strokeWidth={1.75} />
            <span>
              {lockedByAgent ? 'Agent 执行锁定中' : locked ? '已锁定不可删' : '删除节点'}
            </span>
          </button>
        </>
      )}
    </div>,
    document.body,
  );
}
