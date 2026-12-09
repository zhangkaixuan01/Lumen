import type {
  AccessRole,
  CanvasCommentItem,
  CanvasEventPayload,
  CanvasMemoryItem,
  CharacterCardItem,
  GenerationAutonomy,
  ThreadContextUsage,
  ThreadItem,
} from '@/types/canvas';
import {
  type DeepSeekThinkingEffort,
  type MediaQualityTier,
  usePreferencesStore,
} from '@/store/usePreferencesStore';
import {
  API_BASE,
  authHeaders,
  getClientId,
  parseErrorMessage,
  TOKEN_STORAGE_KEY,
} from './client';

export interface RuntimeActiveRunSnapshot {
  id: string;
  thread_id?: string | null;
  goal?: string;
  status: string;
  summary?: string;
  steps?: Record<string, unknown>[];
  pending_confirmations?: Record<string, unknown>[];
  cost?: Record<string, unknown> | null;
  queued_steers?: {
    id?: string;
    message_id?: string;
    content: string;
    thread_id?: string | null;
  }[];
  waiting_titles?: string[];
  pending_titles?: string[];
  pending_task_ids?: string[];
  partial_thinking?: string;
  partial_text?: string;
  client_actions?: Record<string, unknown>[];
  suggestions?: string[];
}

export interface RuntimeSnapshotResponse {
  threads: ThreadItem[];
  messages_by_thread: Record<
    string,
    {
      id: string;
      thread_id: string;
      sender_role: string;
      content: string;
      attachments?: Record<string, unknown>[];
      metadata_json?: Record<string, unknown>;
      created_at: string;
    }[]
  >;
  latest_run: {
    id: string;
    thread_id?: string | null;
    status: string;
    goal: string;
    summary: string;
    reverted?: boolean;
  } | null;
  latest_stream_id?: string | null;
  active_run?: RuntimeActiveRunSnapshot | null;
  active_runs?: RuntimeActiveRunSnapshot[] | null;
  pending_confirmations?:
    | {
        request_id: string;
        run_id?: string;
        thread_id?: string | null;
        action?: string;
        kind?: string;
        message?: string;
        node_ids: string[];
        titles: string[];
        status?: string;
      }[]
    | null;
  thread_context_usage?: Record<string, ThreadContextUsage> | null;
  folder_id?: string | null;
  folder_name?: string | null;
  folder_memories?: CanvasMemoryItem[];
  folder_character_cards?: CharacterCardItem[];
  canvas_character_cards?: CharacterCardItem[];
  comments?: CanvasCommentItem[];
  production_bible?: Record<string, unknown> | null;
  folder_can_edit?: boolean | null;
  folder_access_role?: AccessRole | null;
  folder_pending_request_id?: string | null;
  can_edit?: boolean;
  access_role?: AccessRole;
  owner_id?: string | null;
  owner_name?: string;
  pending_request_id?: string | null;
  tasks: {
    id: string;
    run_id: string;
    title: string;
    assigned_agent: string;
    agent_name?: string;
    agent_color?: string;
    agent_role?: string;
    thread_id?: string;
    target_node_id?: string;
    status: string;
    progress: number;
    error?: string | null;
    awaiting_approval?: boolean;
    estimated_cny?: number;
    modality?: string;
    model_spec?: string | null;
    params?: Record<string, unknown> | null;
    depends_on?: string[];
  }[];
}

export async function fetchCanvasRuntimeSnapshot(
  canvasId: string,
): Promise<RuntimeSnapshotResponse> {
  const res = await fetch(`${API_BASE}/canvases/${canvasId}/runtime-snapshot`, {
    headers: authHeaders(),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '加载运行快照失败'));
  return res.json();
}

export async function triggerReceptionRun(
  canvasId: string,
  message: string,
  options?: {
    threadId?: string | null;
    selectedNodeIds?: string[];
    attachments?: Record<string, unknown>[];
    model?: string;
    thinkingEffort?: DeepSeekThinkingEffort | 'off' | 'fast' | 'expert';
    webSearch?: boolean;
    generationMode?: GenerationAutonomy;
    mediaTier?: MediaQualityTier;
    pointAnchor?: { x: number; y: number } | null;
    annotations?: Record<string, unknown>[];
    viewportRect?: { x: number; y: number; w: number; h: number; zoom?: number } | null;
    characterIds?: string[];
    clientId?: string;
  },
  ): Promise<{
  run_id: string;
  canvas_id: string;
  thread_id: string;
  thread_title?: string | null;
  message_id?: string | null;
  status: string;
}> {
  const prefs = usePreferencesStore.getState();
  const res = await fetch(`${API_BASE}/canvases/${canvasId}/runs`, {
    method: 'POST',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify({
      message,
      thread_id: options?.threadId ?? null,
      selected_node_ids: options?.selectedNodeIds ?? [],
      attachments: options?.attachments ?? [],
      model: options?.model ?? prefs.agentModel,
      thinking_effort: options?.thinkingEffort ?? prefs.agentThinkingEffort,
      web_search: options?.webSearch ?? prefs.agentWebSearch,
      generation_mode: options?.generationMode ?? null,
      media_tier: options?.mediaTier ?? prefs.mediaQualityTier,
      point_anchor: options?.pointAnchor ?? null,
      annotations: options?.annotations ?? [],
      viewport_rect: options?.viewportRect ?? null,
      character_ids: options?.characterIds ?? [],
      client_id: options?.clientId ?? getClientId(),
    }),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '发送对话任务失败'));
  return res.json();
}

export async function stopReceptionRunApi(canvasId: string, runId: string): Promise<void> {
  const res = await fetch(`${API_BASE}/canvases/${canvasId}/runs/${runId}/stop`, {
    method: 'POST',
    headers: authHeaders(),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '停止任务失败'));
}

export async function approveRunGenerationsApi(
  canvasId: string,
  runId: string,
  options?: {
    approvedTaskIds?: string[];
    skippedTaskIds?: string[];
    taskModels?: Record<string, string>;
  },
): Promise<{
  status: string;
  run_id: string;
  approved_task_ids?: string[];
  skipped_task_ids?: string[];
}> {
  const hasTaskModels = Boolean(
    options?.taskModels && Object.keys(options.taskModels).length > 0,
  );
  const hasBody = Boolean(
    options?.approvedTaskIds || options?.skippedTaskIds || hasTaskModels,
  );
  const res = await fetch(`${API_BASE}/canvases/${canvasId}/runs/${runId}/approve`, {
    method: 'POST',
    headers: authHeaders(hasBody ? { 'Content-Type': 'application/json' } : undefined),
    ...(hasBody
      ? {
          body: JSON.stringify({
            ...(options?.approvedTaskIds ? { approved_task_ids: options.approvedTaskIds } : {}),
            ...(options?.skippedTaskIds ? { skipped_task_ids: options.skippedTaskIds } : {}),
            ...(hasTaskModels ? { task_models: options?.taskModels } : {}),
          }),
        }
      : {}),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '确认继续生成失败'));
  return res.json();
}

export async function rejectRunGenerationsApi(
  canvasId: string,
  runId: string,
): Promise<{ status?: string; run_id?: string }> {
  const res = await fetch(`${API_BASE}/canvases/${canvasId}/runs/${runId}/reject-approval`, {
    method: 'POST',
    headers: authHeaders(),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '跳过生成失败'));
  const text = await res.text();
  if (!text) return { status: 'running', run_id: runId };
  try {
    return JSON.parse(text) as { status?: string; run_id?: string };
  } catch {
    return { status: 'running', run_id: runId };
  }
}

export async function revertReceptionRunApi(
  canvasId: string,
  runId: string,
): Promise<{
  run_id: string;
  reverted: number;
  skipped: { node_id: string; title: string; reason: string }[];
}> {
  const res = await fetch(`${API_BASE}/canvases/${canvasId}/runs/${runId}/revert`, {
    method: 'POST',
    headers: authHeaders(),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '撤销本次操作失败'));
  return res.json();
}

export async function confirmAgentActionApi(
  canvasId: string,
  runId: string,
  requestId: string,
  approve: boolean,
): Promise<{
  request_id: string;
  approved: boolean;
  deleted_node_ids?: string[];
}> {
  const res = await fetch(`${API_BASE}/canvases/${canvasId}/runs/${runId}/confirm`, {
    method: 'POST',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify({ request_id: requestId, approve }),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '处理确认请求失败'));
  return res.json();
}

export async function deleteQueuedSteerApi(
  canvasId: string,
  runId: string,
  messageId: string,
): Promise<{
  removed?: boolean;
  message_id?: string;
}> {
  const res = await fetch(
    `${API_BASE}/canvases/${canvasId}/runs/${runId}/steers/${encodeURIComponent(messageId)}`,
    {
      method: 'DELETE',
      headers: authHeaders(),
    },
  );
  if (!res.ok) throw new Error(await parseErrorMessage(res, '移除排队插话失败'));
  const text = await res.text();
  if (!text) return { removed: true, message_id: messageId };
  try {
    return JSON.parse(text) as { removed?: boolean; message_id?: string };
  } catch {
    return { removed: true, message_id: messageId };
  }
}

export async function compactThreadMemoryApi(
  canvasId: string,
  threadId: string,
): Promise<{
  thread_id: string;
  before_tokens: number;
  after_tokens: number;
  compacted: boolean;
  system_tokens?: number;
  tools_tokens?: number;
  message_tokens?: number;
  context_window?: number;
  limit_tokens?: number;
  precompact_tokens?: number;
  compacted_count?: number;
  summary_preview?: string;
  summary?: string;
  message_id?: string | null;
}> {
  const res = await fetch(`${API_BASE}/canvases/${canvasId}/threads/${threadId}/compact`, {
    method: 'POST',
    headers: authHeaders(),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '压缩整理记忆失败'));
  return res.json();
}

export interface PolishNodePromptResponse {
  polished_prompt: string;
  provider: string;
  model_id: string;
}

export interface PolishNodePromptOptions {
  model?: string;
  audio_task_type?: string;
}

export async function polishNodePromptApi(
  nodeId: string,
  prompt: string,
  modality?: 'image' | 'video' | 'audio' | 'text' | string,
  params?: Record<string, unknown>,
  options?: PolishNodePromptOptions,
): Promise<PolishNodePromptResponse> {
  const effectiveModel =
    options?.model ?? (typeof params?.model === 'string' ? params.model : undefined);
  const effectiveAudioTaskType =
    options?.audio_task_type ??
    (typeof params?.audio_task_type === 'string' ? params.audio_task_type : undefined);
  const mergedParams =
    params || effectiveAudioTaskType
      ? {
          ...(params ?? {}),
          ...(effectiveAudioTaskType ? { audio_task_type: effectiveAudioTaskType } : {}),
        }
      : undefined;
  const res = await fetch(`${API_BASE}/nodes/${encodeURIComponent(nodeId)}/polish-prompt`, {
    method: 'POST',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify({
      prompt,
      ...(modality ? { modality } : {}),
      ...(effectiveModel ? { model: effectiveModel } : {}),
      ...(effectiveAudioTaskType ? { audio_task_type: effectiveAudioTaskType } : {}),
      ...(mergedParams ? { params: mergedParams } : {}),
    }),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, 'AI 扩写润色提示词失败'));
  return res.json();
}

export function subscribeCanvasEvents(
  canvasId: string,
  onEvent: (event: CanvasEventPayload) => void,
  initialLastEventId?: string | null,
  onEventId?: (eventId: string) => void,
): () => void {
  const token = localStorage.getItem(TOKEN_STORAGE_KEY) || '';
  const qs = new URLSearchParams();
  if (token) qs.set('token', token);
  if (initialLastEventId && initialLastEventId !== '$') {
    qs.set('last_event_id', initialLastEventId);
  }
  const suffix = qs.toString() ? `?${qs.toString()}` : '';
  const source = new EventSource(`${API_BASE}/canvases/${canvasId}/events${suffix}`);
  const eventTypes: CanvasEventPayload['type'][] = [
    'canvas.patch',
    'canvas.remove',
    'canvas.renamed',
    'node.status',
    'node.output',
    'reception.thinking.delta',
    'reception.message.delta',
    'reception.message.reset_step',
    'reception.message.done',
    'thread.compacted',
    'agent.step',
    'agent.viewport',
    'agent.client_action',
    'agent.confirm.request',
    'agent.confirm.resolved',
    'task.plan.created',
    'task.item.updated',
    'run.started',
    'run.waiting_approval',
    'run.waiting_generation',
    'run.cost',
    'run.steer.queued',
    'run.steer.consumed',
    'run.steer.removed',
    'run.completed',
    'run.failed',
    'run.stopped',
    'run.reverted',
    'memory.saved',
    'collab.presence',
    'collab.spotlight',
    'canvas.permission.updated',
    'canvas.access.revoked',
    'canvas.character_cards.updated',
    'canvas.comments.updated',
    'canvas.settings.updated',
    'notification.created',
  ];

  for (const type of eventTypes) {
    source.addEventListener(type, (raw) => {
      try {
        const msgEvt = raw as MessageEvent;
        const evId = msgEvt.lastEventId;
        if (evId) {
          onEventId?.(evId);
        }
        const parsed = JSON.parse(msgEvt.data) as CanvasEventPayload;
        onEvent(parsed);
      } catch {
        // Ignore malformed frames
      }
    });
  }

  return () => source.close();
}
