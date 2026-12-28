import { agentSetupHint } from '@/lib/agentSetup';
import { getSessionGeneration } from '@/store/useNavigationStore';
import { explicitRunScope, stopReceptionRunApi, triggerReceptionRun } from '@/api/agentRuns';
import { reviewPlan, waitForReviewWrites, type DispatchCommentsToAgentOptions } from './reviewPlan';
import { resolveViewportFlowRect } from '@/lib/viewportGeometry';
import { useCanvasStore } from '@/store/useCanvasStore';
import { useChatStreamStore } from '@/store/useChatStreamStore';
import { usePreferencesStore } from '@/store/usePreferencesStore';
import {
  markRunTerminated,
  placeAgentCursorForSend,
  useRuntimeStore,
} from '@/store/useRuntimeStore';
import type { CanvasCommentItem } from '@/types/canvas';

export interface DispatchCommentsResult {
  dispatched: boolean;
  runId?: string;
  threadId?: string;
  status?: string;
}

function buildCommentPromptText(
  comments: CanvasCommentItem[],
  scopeLabel: '节点' | '画布',
  promptOverride?: string,
): string {
  const custom = (promptOverride ?? '').trim();
  if (custom) return custom;

  const nodesById = new Map(useCanvasStore.getState().nodes.map((n) => [n.id, n]));
  if (comments.length === 1) {
    const c = comments[0];
    const clean = (c.text ?? '').trim();
    const linked = c.node_id ? nodesById.get(c.node_id) : undefined;
    const nodeTitle = linked?.data.title?.trim() || '';
    if (clean) {
      return nodeTitle ? `请处理 [@${nodeTitle}] 的审片评论：${clean}` : clean;
    }
    return nodeTitle
      ? `请按 [@${nodeTitle}] 上的审片评论优化该节点内容`
      : '请按我在画布评论处标记的位置处理对应内容';
  }

  const lines = comments.map((c, idx) => {
    const linked = c.node_id ? nodesById.get(c.node_id) : undefined;
    const titleTag = linked?.data.title?.trim()
      ? `[@${linked.data.title.trim()}] `
      : '[画布] ';
    const body = (c.text ?? '').trim() || '（无正文）';
    const replyCount = c.replies?.length ?? 0;
    const replySuffix = replyCount > 0 ? `（含 ${replyCount} 条讨论回复）` : '';
    return `${idx + 1}. ${titleTag}${body}${replySuffix}`;
  });
  return `请逐一处理当前${scopeLabel}的 ${comments.length} 条审片评论：\n${lines.join('\n')}`;
}

/**
 * Unified entry point for dispatching one or more canvas review comments to the Agent.
 * Handles BYOK guard + explicit continuation, pending node mutation flush, structured `comment_ids`,
 * linked `selected_node_ids`, `pointAnchor`, `viewportRect`, optimistic user message,
 * streaming placeholder, launch cancellation race protection, and right-drawer reveal.
 */
export async function dispatchCommentsToAgent(
  options: DispatchCommentsToAgentOptions,
): Promise<DispatchCommentsResult> {
  const {
    comments,
    promptOverride,
    scopeLabel = '画布',
    bypassByok = false,
    onStart,
    onFinish,
  } = options;

  const validComments = comments.filter((c): c is CanvasCommentItem => Boolean(c?.id));
  if (validComments.length === 0) return { dispatched: false };

  const canvasState = useCanvasStore.getState();
  const rt = useRuntimeStore.getState();
  if (!canvasState.canEditActiveCanvas) {
    rt.showToast('当前画布为只读浏览模式', 'warning');
    return { dispatched: false };
  }
  const submissionSession = getSessionGeneration();
  const originCanvasId = canvasState.activeCanvasId;
  if (!originCanvasId) return { dispatched: false };
  const plan = reviewPlan(options);
  if (!plan.valid || options.reviewed !== plan.snapshot) {
    rt.showToast('批注、目标或执行方式已变化，请重新核对', 'warning');
    return { dispatched: false };
  }

  const curAgentModel = usePreferencesStore.getState().agentModel;
  const setupHint = agentSetupHint(curAgentModel, rt.providerStatus);
  if (!bypassByok && setupHint) {
    rt.setPendingByokAction(() =>
      dispatchCommentsToAgent({ ...options, bypassByok: true }).then(() => undefined),
    );
    rt.showToast(setupHint, 'info');
    rt.openSettingsModal(true, 'providers');
    return { dispatched: false };
  }

  const commentIds = Array.from(new Set(validComments.map((c) => c.id)));
  const selectedNodeIds = plan.targets;

  const single = validComments.length === 1 ? validComments[0] : null;
  const pointAnchor =
    single &&
    !single.node_id &&
    Number.isFinite(single.x) &&
    Number.isFinite(single.y) &&
    !(single.x === 0 && single.y === 0)
      ? { x: single.x, y: single.y }
      : null;

  const promptText = buildCommentPromptText(validComments, scopeLabel, promptOverride);

  const freshThreads = canvasState.threads;
  const receptionThread =
    freshThreads.find((t) => t.role === 'reception_desk') ?? freshThreads[0];
  const hasValidActiveThread = Boolean(
    canvasState.activeThreadId &&
      freshThreads.some((t) => t.id === canvasState.activeThreadId),
  );
  const targetTid =
    (hasValidActiveThread ? canvasState.activeThreadId : null) || receptionThread?.id || '';
  const tempMsgId = `msg_cmt_${Date.now()}_${Math.random().toString(36).slice(2, 6)}`;
  const launchId = `launch_${Date.now()}_${Math.random().toString(36).slice(2, 8)}`;
  const launchKey = targetTid || '__default__';

  onStart?.();
  rt.clearPendingLaunchCancelled(launchKey);

  const existingRun = targetTid ? rt.activeRunsByThread[targetTid] : undefined;
  const isExistingRunLive = Boolean(
    existingRun?.status &&
      existingRun.status !== 'completed' &&
      existingRun.status !== 'failed' &&
      existingRun.status !== 'cancelled' &&
      existingRun.status !== 'stopped',
  );
  const hasQueuedOnThread = Boolean(
    targetTid &&
      rt.queuedSteers.some((qs) =>
        qs.threadId ? qs.threadId === targetTid : targetTid === receptionThread?.id,
      ),
  );
  const hadExistingRun = Boolean(
    targetTid &&
      (isExistingRunLive ||
        useChatStreamStore.getState().streamingByThread[targetTid]?.runId ||
        hasQueuedOnThread),
  );

  const scope = explicitRunScope(selectedNodeIds);
  let requested = false;
  rt.dismissFloatingAgentCard();

  if (targetTid) {
    rt.clearThreadSuggestions(targetTid);
    rt.appendThreadMessage(targetTid, {
      id: tempMsgId,
      role: 'user',
      content: promptText,
      isOptimistic: true,
      selectedNodeIds,
      commentIds,
      ...(pointAnchor ? { pointAnchor } : {}),
      createdAt: new Date().toISOString(),
    });
    if (!hadExistingRun) {
      rt.startThreadStreaming(targetTid, 'pending');
    }
  }

  useCanvasStore.getState().setReceptionOpen(true);
  placeAgentCursorForSend({
    pointAnchor,
    nodeIds: selectedNodeIds,
  });

  try {
    await waitForReviewWrites(selectedNodeIds);
    const canvasAfterFlush = useCanvasStore.getState();
    const rtAfterFlush = useRuntimeStore.getState();
    if (submissionSession !== getSessionGeneration() || canvasAfterFlush.activeCanvasId !== originCanvasId) {
      return { dispatched: false };
    }
    if (rtAfterFlush.isPendingLaunchCancelled(launchKey, launchId)) {
      if (targetTid) {
        rtAfterFlush.removeThreadMessage(targetTid, tempMsgId);
        if (!hadExistingRun) {
          rtAfterFlush.clearThreadStreaming(targetTid, 'pending');
        }
      }
      return { dispatched: false };
    }

    const viewportRect = resolveViewportFlowRect();
    const res = await triggerReceptionRun(originCanvasId, promptText, {
      beforeSend: () => {
        if (rt.isPendingLaunchCancelled(launchKey, launchId)) throw new Error('已取消发送');
        const latest = reviewPlan(options);
        if (!latest.valid || latest.snapshot !== plan.snapshot) {
          throw new Error('批注、目标或执行方式已变化，请重新核对');
        }
        rt.rememberPrompt({
          canvasId: originCanvasId, threadId: targetTid, launchId,
          text: promptText,
          ...scope,
          pointAnchor: pointAnchor ?? undefined,
          commentIds,
        });
        requested = true;
      },
      threadId: targetTid || undefined,
      ...scope,
      generationMode: plan.mode,
      commentIds,
      pointAnchor,
      viewportRect,
    });

    if (submissionSession !== getSessionGeneration()) return { dispatched: false };
    const resolvedTid = res.thread_id || targetTid;
    const rtNow = useRuntimeStore.getState();
    rtNow.bindPromptRun(launchId, res);
    const launchCancelled =
      rtNow.isPendingLaunchCancelled(launchKey, launchId) ||
      Boolean(
        resolvedTid &&
          resolvedTid !== launchKey &&
          rtNow.isPendingLaunchCancelled(resolvedTid, launchId),
      );
    const canvasChanged = useCanvasStore.getState().activeCanvasId !== originCanvasId;
    if (launchCancelled) {
      if (res.run_id) {
        markRunTerminated(res.run_id);
        void stopReceptionRunApi(originCanvasId, res.run_id).catch(() => {});
      }
      if (!canvasChanged && resolvedTid && res.message_id) {
        rtNow.reconcileUserMessageId(resolvedTid, tempMsgId, res.message_id);
      }
      return { dispatched: false };
    }
    if (canvasChanged) return { dispatched: false };

    if (resolvedTid && res.message_id) {
      rtNow.reconcileUserMessageId(resolvedTid, tempMsgId, res.message_id);
    }
    if (res.thread_title && resolvedTid) {
      useCanvasStore.getState().updateThreadTitle(resolvedTid, res.thread_title);
    }

    if (res.status === 'queued') {
      if (!hadExistingRun) {
        if (targetTid) {
          rtNow.clearThreadStreaming(targetTid, 'pending');
        }
        if (resolvedTid && resolvedTid !== targetTid) {
          rtNow.clearThreadStreaming(resolvedTid, 'pending');
        }
      }
      rtNow.showToast('已加入 Agent 队列，将在下一步处理审片评论', 'info');
      rtNow.setComposerBanner({
        kind: 'delivered',
        agentText: '已排队，将在下一步处理审片评论',
      });
    } else {
      if (resolvedTid) {
        useCanvasStore.getState().setActiveThreadId(resolvedTid);
        if (res.run_id) {
          rtNow.startThreadStreaming(resolvedTid, res.run_id);
        }
      }
      rtNow.setActiveRun(res.run_id, res.status, resolvedTid || undefined);
      rtNow.setComposerBanner({
        kind: 'delivered',
        agentText:
          commentIds.length > 1
            ? `Agent 正在逐一处理 ${commentIds.length} 条审片评论…`
            : 'Agent 正在按审片评论执行修改…',
      });
    }
    return {
      dispatched: true,
      runId: res.run_id,
      threadId: resolvedTid || undefined,
      status: res.status,
    };
  } catch (err) {
    if (submissionSession !== getSessionGeneration() || useCanvasStore.getState().activeCanvasId !== originCanvasId) {
      return { dispatched: false };
    }
    const rtErr = useRuntimeStore.getState();
    if (targetTid) {
      rtErr.removeThreadMessage(targetTid, tempMsgId);
      if (!hadExistingRun) {
        rtErr.clearThreadStreaming(targetTid, 'pending');
      }
    }
    if (rtErr.isPendingLaunchCancelled(launchKey, launchId)) return { dispatched: false };
    const msg = err instanceof Error ? err.message : '交给 Agent 处理失败';
    rtErr.showToast(msg, 'warning');
    if (requested) rtErr.setComposerBanner({ kind: 'error', retry: { launchId }, text: msg });
    return { dispatched: false };
  } finally {
    onFinish?.();
  }
}
