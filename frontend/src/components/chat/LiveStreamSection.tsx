import { memo, useCallback, useLayoutEffect, useRef, useState } from 'react';
import { type SelectiveApproveOptions } from '@/components/chat/ApprovalCards';
import { type SendPromptOptions } from '@/components/chat/ChatMessageCard';
import { ClientActionButtons, LiveStreamProgressCard } from '@/components/chat/TaskProgressPanel';
import { useChatStreamStore } from '@/store/useChatStreamStore';
import {
  type QueuedSteerItem,
  type SettingsSection,
  useRuntimeStore,
} from '@/store/useRuntimeStore';
import { type AgentClientAction, type LumenNode } from '@/types/canvas';

interface LiveStreamSectionProps {
  receptionOpen: boolean;
  currentThreadId: string;
  isRunBusy: boolean;
  threadRunStatus: string | null;
  threadRunId: string | null;
  showTaskBoardInCurrent: boolean;
  approvingRunId: string | null;
  rejectingRunId: string | null;
  onApproveRun: (runId: string, opts?: SelectiveApproveOptions) => void;
  onRejectRun: (runId: string, taskIds: string[]) => void;
  nodesById: Map<string, LumenNode>;
  nodesByTitle: Map<string, LumenNode>;
  onFocusNode: (nodeId: string) => void;
  onPreviewNode: (nodeId: string) => void;
  onSendPrompt: (
    text: string,
    explicitNodeIds?: string[],
    opts?: SendPromptOptions,
  ) => Promise<boolean | void> | boolean | void;
  onOpenSettings: (section: SettingsSection) => void;
  visibleQueuedSteers: QueuedSteerItem[];
  busySteerId: string | null;
  onRecallSteer: (steer: QueuedSteerItem) => void;
  onRemoveSteer: (steer: QueuedSteerItem) => void;
  downloadingActionKey: string | null;
  onClientAction: (act: AgentClientAction, key: string) => void;
  readOnly: boolean;
  onStreamContentChange: () => void;
}

/**
 * Isolated leaf subscriber for `useChatStreamStore` (`FE-A-P0-1`, `FE-A-P0-2`).
 * - When `!receptionOpen`, returns `null` with zero store subscription to streaming deltas
 *   and zero `scrollHeight` reads.
 * - When `receptionOpen`, 6–20Hz token deltas re-render ONLY this leaf component, never
 *   the 3,800-line `MainChatDrawer` or its message list.
 */
export const LiveStreamSection = memo(function LiveStreamSection({
  receptionOpen,
  currentThreadId,
  isRunBusy,
  threadRunStatus,
  threadRunId,
  showTaskBoardInCurrent,
  approvingRunId,
  rejectingRunId,
  onApproveRun,
  onRejectRun,
  nodesById,
  nodesByTitle,
  onFocusNode,
  onPreviewNode,
  onSendPrompt,
  onOpenSettings,
  visibleQueuedSteers,
  busySteerId,
  onRecallSteer,
  onRemoveSteer,
  downloadingActionKey,
  onClientAction,
  readOnly,
  onStreamContentChange,
}: LiveStreamSectionProps) {
  const activeStream = useChatStreamStore((s) =>
    receptionOpen && currentThreadId ? s.streamingByThread[currentThreadId] : undefined,
  );
  const effectiveRunId = threadRunId ?? activeStream?.runId ?? null;
  const activeRunCost = useRuntimeStore((s) =>
    receptionOpen && effectiveRunId ? s.runCostByRunId[effectiveRunId] : undefined,
  );
  const [liveThinkingOpen, setLiveThinkingOpen] = useState(true);
  const runStreamKey = activeStream
    ? `${currentThreadId}:${effectiveRunId ?? 'pending'}:${activeStream.startedAt}`
    : '';
  const prevRunStreamKeyRef = useRef('');
  const manualThinkingToggledKeyRef = useRef<string | null>(null);
  const autoCollapsedThinkingKeyRef = useRef<string | null>(null);
  const pendingAutoCollapseScrollRef = useRef(false);

  const toggleLiveThinking = useCallback(() => {
    if (runStreamKey) {
      manualThinkingToggledKeyRef.current = runStreamKey;
    }
    setLiveThinkingOpen((v) => !v);
  }, [runStreamKey]);

  const renderLiveClientActions = useCallback(
    () => (
      <ClientActionButtons
        actions={activeStream?.clientActions ?? []}
        keyPrefix="live"
        downloadingActionKey={downloadingActionKey}
        onClientAction={onClientAction}
        readOnly={readOnly}
      />
    ),
    [activeStream?.clientActions, downloadingActionKey, onClientAction, readOnly],
  );

  useLayoutEffect(() => {
    if (!runStreamKey) {
      prevRunStreamKeyRef.current = '';
      manualThinkingToggledKeyRef.current = null;
      autoCollapsedThinkingKeyRef.current = null;
      pendingAutoCollapseScrollRef.current = false;
      return;
    }
    if (prevRunStreamKeyRef.current !== runStreamKey) {
      prevRunStreamKeyRef.current = runStreamKey;
      pendingAutoCollapseScrollRef.current = false;
      setLiveThinkingOpen(true);
    }
  }, [runStreamKey]);

  useLayoutEffect(() => {
    if (!receptionOpen || !activeStream) return;
    if (
      runStreamKey &&
      activeStream.thinking &&
      activeStream.text &&
      activeStream.text.trim().length > 0 &&
      manualThinkingToggledKeyRef.current !== runStreamKey &&
      autoCollapsedThinkingKeyRef.current !== runStreamKey
    ) {
      autoCollapsedThinkingKeyRef.current = runStreamKey;
      pendingAutoCollapseScrollRef.current = true;
      setLiveThinkingOpen(false);
      return;
    }
    onStreamContentChange();
  }, [
    receptionOpen,
    runStreamKey,
    activeStream,
    activeStream?.text,
    activeStream?.thinking,
    activeStream?.steps.length,
    activeStream?.clientActions?.length,
    activeStream?.suggestions?.length,
    onStreamContentChange,
  ]);

  useLayoutEffect(() => {
    if (pendingAutoCollapseScrollRef.current && !liveThinkingOpen) {
      pendingAutoCollapseScrollRef.current = false;
      if (receptionOpen) {
        onStreamContentChange();
      }
    }
  }, [liveThinkingOpen, receptionOpen, onStreamContentChange]);

  if (!receptionOpen || (!activeStream && !isRunBusy)) {
    return null;
  }

  const liveCostWarn = Boolean(
    activeRunCost &&
    activeRunCost.budgetCny &&
    activeRunCost.budgetCny > 0 &&
    (activeRunCost.spentCny + (activeRunCost.reservedCny ?? 0)) / activeRunCost.budgetCny >= 0.8,
  );

  return (
    <LiveStreamProgressCard
      threadRunStatus={threadRunStatus ?? (activeStream ? 'running' : null)}
      threadRunId={effectiveRunId}
      activeStream={activeStream}
      activeRunCost={activeRunCost}
      liveCostWarn={liveCostWarn}
      liveThinkingOpen={liveThinkingOpen}
      onToggleLiveThinking={toggleLiveThinking}
      showTaskBoardInCurrent={showTaskBoardInCurrent}
      approvingRunId={approvingRunId}
      rejectingRunId={rejectingRunId}
      onApproveRun={onApproveRun}
      onRejectRun={onRejectRun}
      nodesById={nodesById}
      nodesByTitle={nodesByTitle}
      onFocusNode={onFocusNode}
      onPreviewNode={onPreviewNode}
      onSendPrompt={onSendPrompt}
      onOpenSettings={onOpenSettings}
      visibleQueuedSteers={visibleQueuedSteers}
      busySteerId={busySteerId}
      onRecallSteer={onRecallSteer}
      onRemoveSteer={onRemoveSteer}
      readOnly={readOnly}
      renderLiveClientActions={renderLiveClientActions}
    />
  );
});
