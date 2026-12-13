import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import {
  AtSign,
  CheckCircle2,
  CornerDownRight,
  Crosshair,
  MessageSquare,
  MessageSquarePlus,
  RotateCcw,
  Send,
  Sparkles,
  Trash2,
  X,
} from 'lucide-react';
import { ConfirmDialogModal } from '@/components/common/ConfirmDialogModal';
import {
  Avatar,
  Badge,
  Button,
  EmptyState,
  IconButton,
  Input,
  SegmentedControl,
  Skeleton,
  Textarea,
} from '@/components/ui';
import { useEscapeLayer } from '@/hooks/useEscapeLayer';
import { usePresence } from '@/hooks/usePresence';
import {
  createCanvasCommentApi,
  deleteCanvasCommentApi,
  fetchCanvasCommentsApi,
  replyCanvasCommentApi,
  resolveCanvasCommentApi,
  stopReceptionRunApi,
  triggerReceptionRun,
} from '@/lib/api';
import { formatRelativeTime } from '@/lib/formatTime';
import { useI18n } from '@/lib/i18n';
import { LAYERS } from '@/lib/layers';
import { useAuthStore } from '@/store/useAuthStore';
import { flushPendingNodeMutations, useCanvasStore } from '@/store/useCanvasStore';
import { useChatStreamStore } from '@/store/useChatStreamStore';
import { markRunTerminated, useRuntimeStore } from '@/store/useRuntimeStore';
import type { CanvasCommentItem, LumenNode } from '@/types/canvas';

const EMPTY_NODES: LumenNode[] = [];
const EMPTY_COMMENTS: CanvasCommentItem[] = [];

type CommentFilterTab = 'unresolved' | 'resolved' | 'all';

export function CanvasCommentsModal({
  onFocusNode,
}: {
  onFocusNode?: (nodeId: string) => void;
}) {
  const commentsModalOpen = useRuntimeStore((s) => s.commentsModalOpen);
  const targetNodeId = useRuntimeStore((s) => s.commentsTargetNodeId);
  const openCommentsModal = useRuntimeStore((s) => s.openCommentsModal);
  const receptionWidth = useRuntimeStore((s) => s.receptionWidth);
  const showToast = useRuntimeStore((s) => s.showToast);
  const pulseHighlightNode = useRuntimeStore((s) => s.pulseHighlightNode);
  const requestViewportFocus = useRuntimeStore((s) => s.requestViewportFocus);
  const openSettingsModal = useRuntimeStore((s) => s.openSettingsModal);
  const setActiveRun = useRuntimeStore((s) => s.setActiveRun);
  const appendThreadMessage = useRuntimeStore((s) => s.appendThreadMessage);
  const reconcileUserMessageId = useRuntimeStore((s) => s.reconcileUserMessageId);
  const startThreadStreaming = useRuntimeStore((s) => s.startThreadStreaming);
  const clearThreadStreaming = useRuntimeStore((s) => s.clearThreadStreaming);
  const setComposerBanner = useRuntimeStore((s) => s.setComposerBanner);
  const setPendingByokAction = useRuntimeStore((s) => s.setPendingByokAction);

  const activeCanvasId = useCanvasStore((s) => s.activeCanvasId);
  const canEditActiveCanvas = useCanvasStore((s) => s.canEditActiveCanvas);
  const receptionOpen = useCanvasStore((s) => s.receptionOpen);
  const comments = useCanvasStore((s) => s.canvasSettings.comments ?? EMPTY_COMMENTS);
  const setServerComments = useCanvasStore((s) => s.setServerComments);
  const setReceptionOpen = useCanvasStore((s) => s.setReceptionOpen);
  const threads = useCanvasStore((s) => s.threads);
  const activeThreadId = useCanvasStore((s) => s.activeThreadId);
  const nodes = useCanvasStore((s) => (commentsModalOpen ? s.nodes : EMPTY_NODES));

  const currentUser = useAuthStore((s) => s.user);
  const currentUserId = currentUser?.id;
  const { locale } = useI18n();

  const presence = usePresence(commentsModalOpen, 200);

  const [filterTab, setFilterTab] = useState<CommentFilterTab>('unresolved');
  const [loading, setLoading] = useState(false);
  const [newCommentText, setNewCommentText] = useState('');
  const [composerNodeId, setComposerNodeId] = useState<string | null>(null);
  const [posting, setPosting] = useState(false);
  const [replyOpenId, setReplyOpenId] = useState<string | null>(null);
  const [replyDraftById, setReplyDraftById] = useState<Record<string, string>>({});
  const [busyKey, setBusyKey] = useState<string | null>(null);
  const [pendingDeleteComment, setPendingDeleteComment] = useState<CanvasCommentItem | null>(null);

  const composerTextareaRef = useRef<HTMLTextAreaElement | null>(null);

  const setCommentsModalOpen = useCallback(
    (next: boolean) => {
      openCommentsModal(next);
    },
    [openCommentsModal],
  );

  useEscapeLayer(
    commentsModalOpen,
    () => {
      if (pendingDeleteComment) return true;
      if (replyOpenId) {
        setReplyOpenId(null);
        return true;
      }
      setCommentsModalOpen(false);
      return true;
    },
    LAYERS.COMMENTS_DRAWER,
  );

  useEffect(() => {
    if (!commentsModalOpen) {
      setPendingDeleteComment(null);
    }
  }, [commentsModalOpen]);

  const nodesById = useMemo(() => {
    const map = new Map<string, LumenNode>();
    for (const n of nodes) {
      if (!n.hidden) map.set(n.id, n);
    }
    return map;
  }, [nodes]);

  const selectedMediaNode = useMemo(() => {
    const selected = nodes.filter((n) => n.selected && !n.hidden && n.type === 'mediaNode');
    return selected.length === 1 ? selected[0] : null;
  }, [nodes]);

  // Sync composer target node when drawer opens or targetNodeId changes
  useEffect(() => {
    if (!commentsModalOpen) return;
    if (targetNodeId) {
      setComposerNodeId(targetNodeId);
    } else if (selectedMediaNode) {
      setComposerNodeId(selectedMediaNode.id);
    } else {
      setComposerNodeId(null);
    }
  }, [commentsModalOpen, targetNodeId, selectedMediaNode?.id]);

  // Fetch latest comments on open
  useEffect(() => {
    if (!commentsModalOpen || !activeCanvasId) return;
    let cancelled = false;
    setLoading(true);
    fetchCanvasCommentsApi(activeCanvasId)
      .then((list) => {
        if (!cancelled) {
          setServerComments(list);
        }
      })
      .catch(() => {
        // Keep hydrated canvasSettings.comments if endpoint returns error
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [commentsModalOpen, activeCanvasId, setServerComments]);

  const applyMutationResult = useCallback(
    (
      res: { items?: CanvasCommentItem[]; comment?: CanvasCommentItem; deleted_id?: string },
      fallbackUpdater: (prev: CanvasCommentItem[]) => CanvasCommentItem[],
    ) => {
      if (Array.isArray(res.items)) {
        setServerComments(res.items);
        return;
      }
      const prev = useCanvasStore.getState().canvasSettings.comments ?? EMPTY_COMMENTS;
      setServerComments(fallbackUpdater(prev));
    },
    [setServerComments],
  );

  const unresolvedCount = useMemo(
    () => comments.reduce((acc, c) => acc + (c.resolved ? 0 : 1), 0),
    [comments],
  );
  const resolvedCount = comments.length - unresolvedCount;

  const scopedComments = useMemo(() => {
    const base = targetNodeId ? comments.filter((c) => c.node_id === targetNodeId) : comments;
    const filtered = base.filter((c) => {
      if (filterTab === 'unresolved') return !c.resolved;
      if (filterTab === 'resolved') return Boolean(c.resolved);
      return true;
    });
    return [...filtered].sort((a, b) => {
      const ta = Date.parse(a.created_at || '') || 0;
      const tb = Date.parse(b.created_at || '') || 0;
      return tb - ta;
    });
  }, [comments, filterTab, targetNodeId]);

  const scopedUnresolvedComments = useMemo(() => {
    const base = targetNodeId ? comments.filter((c) => c.node_id === targetNodeId) : comments;
    return base.filter((c) => !c.resolved);
  }, [comments, targetNodeId]);

  const handleLocateNode = useCallback(
    (nid: string) => {
      if (!nid) return;
      pulseHighlightNode(nid);
      if (onFocusNode) {
        onFocusNode(nid);
      } else {
        requestViewportFocus({ nodeIds: [nid], highlight: true, ts: Date.now() });
      }
    },
    [onFocusNode, pulseHighlightNode, requestViewportFocus],
  );

  const handleCreateComment = async () => {
    const clean = newCommentText.trim();
    const originCanvasId = useCanvasStore.getState().activeCanvasId || activeCanvasId;
    if (!clean || !originCanvasId || posting) return;
    setPosting(true);
    try {
      const linkedNode = composerNodeId ? nodesById.get(composerNodeId) : undefined;
      const res = await createCanvasCommentApi(originCanvasId, {
        text: clean,
        node_id: composerNodeId || null,
        x: linkedNode ? Math.round(linkedNode.position.x) : 0,
        y: linkedNode ? Math.round(linkedNode.position.y) : 0,
      });
      if (useCanvasStore.getState().activeCanvasId !== originCanvasId) return;
      const optimistic: CanvasCommentItem =
        res.comment ?? {
          id: `cmt_${Date.now()}`,
          x: linkedNode ? Math.round(linkedNode.position.x) : 0,
          y: linkedNode ? Math.round(linkedNode.position.y) : 0,
          text: clean,
          author: currentUser?.nickname || currentUser?.username || '我',
          author_id: currentUserId,
          created_at: new Date().toISOString(),
          node_id: composerNodeId || null,
          resolved: false,
          replies: [],
        };
      applyMutationResult(res, (prev) => [...prev, optimistic]);
      setNewCommentText('');
      if (filterTab === 'resolved') {
        setFilterTab('unresolved');
      }
      showToast('已发布审片批注', 'success');
    } catch (err) {
      if (useCanvasStore.getState().activeCanvasId !== originCanvasId) return;
      showToast(err instanceof Error ? err.message : '发布批注失败', 'warning');
    } finally {
      setPosting(false);
    }
  };

  const handleReplyComment = async (commentId: string) => {
    const clean = (replyDraftById[commentId] ?? '').trim();
    const originCanvasId = useCanvasStore.getState().activeCanvasId || activeCanvasId;
    if (!clean || !originCanvasId || busyKey) return;
    const key = `reply:${commentId}`;
    setBusyKey(key);
    try {
      const res = await replyCanvasCommentApi(originCanvasId, commentId, clean);
      if (useCanvasStore.getState().activeCanvasId !== originCanvasId) return;
      applyMutationResult(res, (prev) =>
        prev.map((c) =>
          c.id === commentId
            ? (res.comment ?? {
                ...c,
                replies: [
                  ...(c.replies ?? []),
                  {
                    id: `rep_${Date.now()}`,
                    author: currentUser?.nickname || currentUser?.username || '我',
                    author_id: currentUserId,
                    text: clean,
                    created_at: new Date().toISOString(),
                  },
                ],
              })
            : c,
        ),
      );
      setReplyDraftById((prev) => ({ ...prev, [commentId]: '' }));
      setReplyOpenId(null);
    } catch (err) {
      if (useCanvasStore.getState().activeCanvasId !== originCanvasId) return;
      showToast(err instanceof Error ? err.message : '回复批注失败', 'warning');
    } finally {
      setBusyKey(null);
    }
  };

  const handleToggleResolve = async (c: CanvasCommentItem) => {
    const originCanvasId = useCanvasStore.getState().activeCanvasId || activeCanvasId;
    if (!originCanvasId || busyKey) return;
    const nextResolved = !c.resolved;
    const key = `resolve:${c.id}`;
    setBusyKey(key);
    try {
      const res = await resolveCanvasCommentApi(originCanvasId, c.id, nextResolved);
      if (useCanvasStore.getState().activeCanvasId !== originCanvasId) return;
      applyMutationResult(res, (prev) =>
        prev.map((item) =>
          item.id === c.id ? (res.comment ?? { ...item, resolved: nextResolved }) : item,
        ),
      );
      showToast(nextResolved ? '批注已标记为已解决' : '批注已重新打开', 'info');
    } catch (err) {
      if (useCanvasStore.getState().activeCanvasId !== originCanvasId) return;
      showToast(err instanceof Error ? err.message : '更新批注状态失败', 'warning');
    } finally {
      setBusyKey(null);
    }
  };

  const handleDeleteComment = async (commentId: string) => {
    const originCanvasId = useCanvasStore.getState().activeCanvasId || activeCanvasId;
    if (!originCanvasId || busyKey) return;
    const key = `delete:${commentId}`;
    setBusyKey(key);
    try {
      const res = await deleteCanvasCommentApi(originCanvasId, commentId);
      if (useCanvasStore.getState().activeCanvasId !== originCanvasId) return;
      applyMutationResult(res, (prev) => prev.filter((item) => item.id !== commentId));
      setPendingDeleteComment(null);
      showToast('已删除该条批注', 'info');
    } catch (err) {
      if (useCanvasStore.getState().activeCanvasId !== originCanvasId) return;
      showToast(err instanceof Error ? err.message : '删除批注失败', 'warning');
    } finally {
      setBusyKey(null);
    }
  };

  const dispatchAgentFixPromptRef = useRef<
    (promptText: string, selectedNodeIds: string[], bypassByok?: boolean) => Promise<void>
  >(async () => {});

  const dispatchAgentFixPrompt = async (
    promptText: string,
    selectedNodeIds: string[],
    bypassByok = false,
  ) => {
    if (!useCanvasStore.getState().canEditActiveCanvas) {
      showToast('当前画布为只读浏览模式', 'warning');
      return;
    }
    const originCanvasId = useCanvasStore.getState().activeCanvasId || activeCanvasId;
    if (!originCanvasId || busyKey) return;

    const providerStatus = useRuntimeStore.getState().providerStatus;
    if (!bypassByok && providerStatus.loaded && !providerStatus.deepseekEnabled) {
      setPendingByokAction(() =>
        dispatchAgentFixPromptRef.current(promptText, selectedNodeIds, true),
      );
      showToast('请先配置 DeepSeek API Key，保存后将自动交给 Agent 修改', 'info');
      openSettingsModal(true, 'providers');
      return;
    }

    const freshThreads = useCanvasStore.getState().threads;
    const receptionThread =
      freshThreads.find((t) => t.role === 'reception_desk') ?? freshThreads[0];
    const targetTid = useCanvasStore.getState().activeThreadId || receptionThread?.id || '';
    const tempMsgId = `msg_cmt_${Date.now()}`;
    const launchId = `launch_${Date.now()}_${Math.random().toString(36).slice(2, 8)}`;
    const launchKey = targetTid || '__default__';

    setBusyKey('agent_fix');
    useRuntimeStore.getState().clearPendingLaunchCancelled(launchKey);
    const rtPre = useRuntimeStore.getState();
    const existingRun = targetTid ? rtPre.activeRunsByThread[targetTid] : undefined;
    const isExistingRunLive = Boolean(
      existingRun?.status &&
        existingRun.status !== 'completed' &&
        existingRun.status !== 'failed' &&
        existingRun.status !== 'cancelled' &&
        existingRun.status !== 'stopped',
    );
    const hadExistingRun = Boolean(
      targetTid &&
        (isExistingRunLive || useChatStreamStore.getState().streamingByThread[targetTid]?.runId),
    );
    if (targetTid) {
      appendThreadMessage(targetTid, {
        id: tempMsgId,
        role: 'user',
        content: promptText,
        isOptimistic: true,
        selectedNodeIds,
        createdAt: new Date().toISOString(),
      });
      if (!hadExistingRun) {
        startThreadStreaming(targetTid, 'pending');
      }
    }

    setReceptionOpen(true);
    if (typeof window !== 'undefined' && window.innerWidth < 1024) {
      openCommentsModal(false);
    }

    try {
      if (selectedNodeIds.length > 0) {
        await flushPendingNodeMutations(selectedNodeIds);
      }
      if (
        useCanvasStore.getState().activeCanvasId !== originCanvasId ||
        useRuntimeStore.getState().isPendingLaunchCancelled(launchKey, launchId)
      ) {
        return;
      }
      const res = await triggerReceptionRun(originCanvasId, promptText, {
        threadId: targetTid || undefined,
        selectedNodeIds,
      });
      const resolvedTid = res.thread_id || targetTid;
      const rtNow = useRuntimeStore.getState();
      const launchCancelled =
        rtNow.isPendingLaunchCancelled(launchKey, launchId) ||
        Boolean(resolvedTid && resolvedTid !== launchKey && rtNow.isPendingLaunchCancelled(resolvedTid, launchId));
      const canvasChanged = useCanvasStore.getState().activeCanvasId !== originCanvasId;
      if (launchCancelled) {
        if (res.run_id) {
          markRunTerminated(res.run_id);
          void stopReceptionRunApi(originCanvasId, res.run_id).catch(() => {});
        }
        return;
      }
      if (canvasChanged) return;
      if (resolvedTid && res.message_id) {
        reconcileUserMessageId(resolvedTid, tempMsgId, res.message_id);
      }
      if (res.status === 'queued') {
        showToast('已加入 Agent 队列，将在下一步处理审片批注', 'info');
        setComposerBanner({ kind: 'delivered', agentText: '已排队，将在下一步处理审片批注' });
      } else {
        if (resolvedTid) {
          useCanvasStore.getState().setActiveThreadId(resolvedTid);
          if (res.run_id) {
            startThreadStreaming(resolvedTid, res.run_id);
          }
        }
        setActiveRun(res.run_id, res.status, resolvedTid || undefined);
        setComposerBanner({ kind: 'delivered', agentText: 'Agent 正在按审片批注执行修改...' });
      }
    } catch (err) {
      if (useCanvasStore.getState().activeCanvasId !== originCanvasId) return;
      if (targetTid && !hadExistingRun) clearThreadStreaming(targetTid);
      const msg = err instanceof Error ? err.message : '交给 Agent 修改失败';
      showToast(msg, 'warning');
      setComposerBanner({ kind: 'error', text: msg });
    } finally {
      setBusyKey(null);
    }
  };
  dispatchAgentFixPromptRef.current = dispatchAgentFixPrompt;

  const handleAskAgentSingle = (c: CanvasCommentItem) => {
    const linked = c.node_id ? nodesById.get(c.node_id) : undefined;
    const nodeTitle = linked?.data.title?.trim() || '';
    const promptText = `请根据审片批注修改${nodeTitle ? `节点 [@${nodeTitle}]` : '画布内容'}：「${c.text}」，修改完成后将该批注标记为已解决。`;
    void dispatchAgentFixPrompt(promptText, c.node_id ? [c.node_id] : []);
  };

  const handleAskAgentBatchAll = () => {
    const pendingList = scopedUnresolvedComments;
    if (pendingList.length < 2) return;
    const nodeIds = Array.from(
      new Set(pendingList.map((c) => c.node_id).filter((id): id is string => Boolean(id))),
    );
    const lines = pendingList.map((c, idx) => {
      const linked = c.node_id ? nodesById.get(c.node_id) : undefined;
      const titleTag = linked?.data.title ? `[@${linked.data.title}] ` : '[画布全局] ';
      return `${idx + 1}. ${titleTag}「${c.text}」（批注ID: ${c.id}）`;
    });
    const promptText = `请逐一处理当前${targetNodeId ? '节点' : '画布'}的 ${pendingList.length} 条待办审片批注，修改对应节点内容并在完成后将各条批注标记为已解决：\n${lines.join('\n')}`;
    void dispatchAgentFixPrompt(promptText, nodeIds);
  };

  // Keep reactive reference to threads/activeThreadId so selector contract remains warm
  void threads;
  void activeThreadId;

  if (!presence.mounted || typeof document === 'undefined') return null;

  const targetFilterNode = targetNodeId ? nodesById.get(targetNodeId) : undefined;
  const composerTargetNode = composerNodeId ? nodesById.get(composerNodeId) : undefined;
  const computedRight = receptionOpen ? receptionWidth + 12 : 12;

  return (
    <>
      {createPortal(
        <div
          role="dialog"
      aria-modal="false"
      aria-label="审片批注抽屉"
      style={{
        zIndex: LAYERS.COMMENTS_DRAWER,
        right: computedRight,
        transformOrigin: 'right center',
      }}
      onKeyDown={(e) => {
        if (e.key !== 'Escape') e.stopPropagation();
      }}
      className={`fixed top-13 bottom-3 flex w-[min(384px,calc(100vw-24px))] flex-col overflow-hidden rounded-[12px] border border-line-strong bg-elevated text-[12px] text-fg shadow-lm-lg transition-[opacity,transform,right] duration-180 ease-[cubic-bezier(0.2,0.8,0.2,1)] ${
        presence.active
          ? 'translate-x-0 scale-100 opacity-100'
          : 'pointer-events-none translate-x-2 scale-[0.98] opacity-0'
      }`}
    >
      {/* Header */}
      <header className="flex flex-col gap-3 border-b border-line px-[18px] pt-4 pb-3.5">
        <div className="flex items-center justify-between gap-2">
          <div className="flex min-w-0 items-center gap-2">
            <span className="flex h-7 w-7 shrink-0 items-center justify-center rounded-[8px] border border-accent/25 bg-accent-soft text-accent">
              <MessageSquare className="h-3.5 w-3.5" />
            </span>
            <div className="flex min-w-0 items-center gap-1.5">
              <span className="truncate text-[14px] font-semibold text-fg">审片批注</span>
              {unresolvedCount > 0 && <Badge tone="accent">{unresolvedCount} 待处理</Badge>}
            </div>
          </div>

          <div className="flex shrink-0 items-center gap-1.5">
            {canEditActiveCanvas && scopedUnresolvedComments.length >= 2 && (
              <Button
                variant="secondary"
                size="sm"
                disabled={Boolean(busyKey)}
                icon={<Sparkles className="h-3 w-3 text-accent" />}
                onClick={handleAskAgentBatchAll}
              >
                一键处理全部
              </Button>
            )}
            <IconButton
              size="sm"
              onClick={() => setCommentsModalOpen(false)}
              aria-label="关闭审片批注"
              className="-mr-1"
            >
              <X className="h-4 w-4" />
            </IconButton>
          </div>
        </div>

        {/* Filter Tabs */}
        <SegmentedControl<CommentFilterTab>
          fullWidth
          size="sm"
          value={filterTab}
          onChange={setFilterTab}
          options={[
            { value: 'unresolved', label: `待处理 (${unresolvedCount})` },
            { value: 'resolved', label: `已解决 (${resolvedCount})` },
            { value: 'all', label: `全部 (${comments.length})` },
          ]}
        />

        {/* Scoped Node Filter Chip */}
        {targetNodeId && (
          <div className="flex items-center justify-between gap-2 rounded-[8px] border border-accent/25 bg-accent-soft px-2.5 py-1.5 text-[12px]">
            <span className="truncate font-medium text-accent">
              当前筛选：@{targetFilterNode?.data.title || '指定节点'}
            </span>
            <button
              type="button"
              onClick={() => openCommentsModal(true, null)}
              className="shrink-0 font-medium text-fg underline-offset-2 hover:underline cursor-pointer"
            >
              查看全画布
            </button>
          </div>
        )}
      </header>

      {/* Composer (Works for BOTH editors & read-only team reviewers) */}
      <div className="border-b border-line bg-panel/60 px-[18px] py-3.5">
        <div className="mb-2 flex items-center justify-between gap-2">
          <div className="flex min-w-0 items-center gap-1.5">
            {composerTargetNode ? (
              <Badge tone="accent" className="max-w-[220px]">
                <AtSign className="h-3 w-3 shrink-0" />
                <span className="truncate">{composerTargetNode.data.title || '选中节点'}</span>
                <button
                  type="button"
                  title="切换为画布全局批注"
                  onClick={() => setComposerNodeId(null)}
                  className="ml-0.5 rounded-[4px] p-0.5 hover:bg-accent/20 cursor-pointer"
                >
                  <X className="h-2.5 w-2.5" />
                </button>
              </Badge>
            ) : (
              <Badge tone="neutral">
                <MessageSquarePlus className="h-3 w-3 shrink-0" />
                <span>画布全局批注</span>
              </Badge>
            )}

            {!composerTargetNode && selectedMediaNode && (
              <button
                type="button"
                onClick={() => setComposerNodeId(selectedMediaNode.id)}
                className="truncate text-[11px] text-fg-muted hover:text-fg cursor-pointer"
              >
                + 关联「{selectedMediaNode.data.title}」
              </button>
            )}
          </div>
          <span className="shrink-0 text-[11px] text-fg-faint tabular-nums">
            {newCommentText.length}/500
          </span>
        </div>

        <Textarea
          ref={composerTextareaRef}
          rows={2}
          maxLength={500}
          value={newCommentText}
          onChange={(e) => setNewCommentText(e.target.value)}
          onKeyDown={(e) => {
            if (e.nativeEvent.isComposing || e.keyCode === 229) return;
            if (e.key === 'Enter' && (e.metaKey || e.ctrlKey || !e.shiftKey)) {
              e.preventDefault();
              void handleCreateComment();
            }
          }}
          placeholder={
            canEditActiveCanvas
              ? '输入修改批注（Enter 发布，可一键交给 Agent 修改）...'
              : '只读审阅模式：输入你的审片意见（Enter 发布）...'
          }
          className="resize-none text-[12px]"
        />

        <div className="mt-2 flex items-center justify-between gap-2">
          <span className="text-[11px] text-fg-faint">Shift+Enter 换行 · Enter 发送</span>
          <Button
            variant="primary"
            size="sm"
            loading={posting}
            disabled={!newCommentText.trim() || posting}
            icon={<Send className="h-3 w-3" />}
            onClick={() => void handleCreateComment()}
          >
            发布批注
          </Button>
        </div>
      </div>

      {/* Comments Feed */}
      <div className="min-h-0 flex-1 space-y-2.5 overflow-y-auto p-[18px]">
        {loading && comments.length === 0 ? (
          <div className="space-y-2.5">
            <Skeleton className="h-28 w-full rounded-[10px]" />
            <Skeleton className="h-28 w-full rounded-[10px]" />
          </div>
        ) : scopedComments.length === 0 ? (
          <EmptyState
            icon={<MessageSquare className="h-5 w-5" />}
            title={
              filterTab === 'unresolved'
                ? '暂无待处理的审片批注'
                : filterTab === 'resolved'
                  ? '暂无已解决的批注记录'
                  : '当前还没有任何审片批注'
            }
            description="在上方输入修改建议，或右键任意画布节点选择「审片批注」定向挂靠。"
            className="py-10"
          />
        ) : (
          scopedComments.map((c) => {
            const linkedNode = c.node_id ? nodesById.get(c.node_id) : undefined;
            const canManage =
              canEditActiveCanvas ||
              (Boolean(currentUserId) && Boolean(c.author_id) && c.author_id === currentUserId);
            const isReplyOpen = replyOpenId === c.id;
            const replyDraft = replyDraftById[c.id] ?? '';

            return (
              <div
                key={c.id}
                className={`rounded-[10px] border p-3 transition-colors ${
                  c.resolved
                    ? 'border-line bg-control/45 opacity-80'
                    : 'border-line bg-panel shadow-lm-sm'
                }`}
              >
                {/* Author & Timestamp Row */}
                <div className="flex items-center justify-between gap-2">
                  <div className="flex min-w-0 items-center gap-2">
                    <Avatar
                      src={
                        c.author_id && c.author_id === currentUserId
                          ? (currentUser?.avatar_url ?? c.author_avatar_url)
                          : c.author_avatar_url
                      }
                      name={c.author || '协作者'}
                      seed={c.author_id || c.author || c.id}
                      size={26}
                    />
                    <span className="truncate text-[12px] font-semibold text-fg">
                      {c.author || '协作者'}
                    </span>
                    <span className="shrink-0 text-[11px] text-fg-faint tabular-nums">
                      {formatRelativeTime(c.created_at, locale)}
                    </span>
                  </div>

                  {c.resolved && (
                    <Badge tone="ok">
                      <CheckCircle2 className="h-2.5 w-2.5" />
                      <span>已解决</span>
                    </Badge>
                  )}
                </div>

                {/* Linked Node Locate Chip */}
                {c.node_id && (
                  <div className="mt-2">
                    <button
                      type="button"
                      onClick={() => handleLocateNode(c.node_id!)}
                      className="inline-flex max-w-full items-center gap-1 rounded-[6px] border border-line bg-control px-2 py-0.5 text-[11px] font-medium text-fg transition-colors hover:border-accent/40 hover:text-accent cursor-pointer"
                    >
                      <Crosshair className="h-2.5 w-2.5 shrink-0 text-accent" />
                      <span className="truncate">
                        [{linkedNode?.data.title || '关联画布节点'}]
                      </span>
                    </button>
                  </div>
                )}

                {/* Comment Body */}
                <p className="mt-2 whitespace-pre-wrap text-[13px] leading-relaxed text-fg">
                  {c.text}
                </p>

                {/* Replies List */}
                {(c.replies?.length ?? 0) > 0 && (
                  <div className="mt-2.5 space-y-1.5 border-l-2 border-line-strong pl-2.5">
                    {c.replies!.map((rep) => (
                      <div
                        key={rep.id}
                        className="rounded-[8px] bg-control/75 px-2.5 py-1.5 text-[12px]"
                      >
                        <div className="flex items-center justify-between gap-1.5">
                          <div className="flex min-w-0 items-center gap-1.5">
                            <Avatar
                              src={
                                rep.author_id && rep.author_id === currentUserId
                                  ? (currentUser?.avatar_url ?? rep.author_avatar_url)
                                  : rep.author_avatar_url
                              }
                              name={rep.author}
                              seed={rep.author_id || rep.author || rep.id}
                              size={18}
                            />
                            <span className="truncate font-medium text-fg">{rep.author}</span>
                          </div>
                          <span className="shrink-0 text-[11px] text-fg-faint tabular-nums">
                            {formatRelativeTime(rep.created_at, locale)}
                          </span>
                        </div>
                        <p className="mt-1 whitespace-pre-wrap text-fg-muted">{rep.text}</p>
                      </div>
                    ))}
                  </div>
                )}

                {/* Inline Reply Input */}
                {isReplyOpen && (
                  <div className="mt-2.5 flex items-center gap-1.5">
                    <Input
                      type="text"
                      autoFocus
                      maxLength={300}
                      value={replyDraft}
                      onChange={(e) =>
                        setReplyDraftById((prev) => ({ ...prev, [c.id]: e.target.value }))
                      }
                      onKeyDown={(e) => {
                        if (e.nativeEvent.isComposing || e.keyCode === 229) return;
                        if (e.key === 'Enter') {
                          e.preventDefault();
                          void handleReplyComment(c.id);
                        } else if (e.key === 'Escape') {
                          e.stopPropagation();
                          setReplyOpenId(null);
                        }
                      }}
                      placeholder="输入回复（Enter 发送）..."
                      className="h-7 text-[12px]"
                    />
                    <Button
                      variant="primary"
                      size="sm"
                      disabled={!replyDraft.trim() || busyKey === `reply:${c.id}`}
                      onClick={() => void handleReplyComment(c.id)}
                    >
                      发送
                    </Button>
                  </div>
                )}

                {/* Card Footer Actions */}
                <div className="mt-2.5 flex flex-wrap items-center justify-between gap-1.5 border-t border-line pt-2">
                  <div className="flex flex-wrap items-center gap-1">
                    <button
                      type="button"
                      onClick={() => setReplyOpenId((cur) => (cur === c.id ? null : c.id))}
                      className="inline-flex h-7 items-center gap-1 rounded-[6px] px-2 text-[11px] font-medium text-fg-muted transition-colors hover:bg-hover hover:text-fg cursor-pointer"
                    >
                      <CornerDownRight className="h-3 w-3" />
                      <span>回复</span>
                    </button>

                    {canManage && (
                      <button
                        type="button"
                        disabled={Boolean(busyKey)}
                        onClick={() => void handleToggleResolve(c)}
                        className="inline-flex h-7 items-center gap-1 rounded-[6px] px-2 text-[11px] font-medium text-fg-muted transition-colors hover:bg-hover hover:text-fg disabled:opacity-45 cursor-pointer"
                      >
                        {c.resolved ? (
                          <>
                            <RotateCcw className="h-3 w-3" />
                            <span>重新打开</span>
                          </>
                        ) : (
                          <>
                            <CheckCircle2 className="h-3 w-3 text-ok" />
                            <span>标记解决</span>
                          </>
                        )}
                      </button>
                    )}

                    {canManage && (
                      <IconButton
                        size="xs"
                        tone="danger"
                        disabled={Boolean(busyKey)}
                        onClick={() => setPendingDeleteComment(c)}
                        title="删除批注"
                      >
                        <Trash2 className="h-3 w-3" />
                      </IconButton>
                    )}
                  </div>

                  {canEditActiveCanvas && !c.resolved && (
                    <Button
                      variant="primary"
                      size="sm"
                      disabled={Boolean(busyKey)}
                      icon={<Sparkles className="h-3 w-3" />}
                      onClick={() => handleAskAgentSingle(c)}
                    >
                      交给 Agent 修改
                    </Button>
                  )}
                </div>
              </div>
            );
          })
        )}
      </div>
    </div>,
        document.body,
      )}

      <ConfirmDialogModal
        open={Boolean(pendingDeleteComment)}
        danger
        loading={
          Boolean(pendingDeleteComment) && busyKey === `delete:${pendingDeleteComment?.id}`
        }
        confirmLabel="确认删除"
        title="删除审片批注"
        description={
          pendingDeleteComment
            ? `确定要删除这条审片批注「${pendingDeleteComment.text.slice(0, 40)}${pendingDeleteComment.text.length > 40 ? '...' : ''}」吗？删除后将无法恢复。`
            : ''
        }
        onCancel={() => {
          if (!busyKey) setPendingDeleteComment(null);
        }}
        onConfirm={() => {
          if (pendingDeleteComment) {
            void handleDeleteComment(pendingDeleteComment.id);
          }
        }}
      />
    </>
  );
}
