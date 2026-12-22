import { buildUploadedNodeOutput } from '@/api/library';
import {
  AGENT_MODEL_OPTIONS,
  isAgentProviderConfigured,
} from '@/config/agentPreferences';
import { triggerReceptionRun, uploadAssetApi } from '@/lib/api';
import {
  resolveEffectiveGenerationMode,
  syncUserGenerationModePreference,
} from '@/lib/generationModeSync';
import { findNonOverlappingPosition } from '@/lib/viewportGeometry';
import { useAuthStore } from '@/store/useAuthStore';
import { flushPendingNodeMutations, useCanvasStore } from '@/store/useCanvasStore';
import {
  type AgentModelSpec,
  type DeepSeekThinkingEffort,
  usePreferencesStore,
} from '@/store/usePreferencesStore';
import {
  getLatestStreamId,
  setLatestStreamId,
  useRuntimeStore,
} from '@/store/useRuntimeStore';
import type {
  GenerationAutonomy,
  MessageAttachmentItem,
  NodeModality,
  SelectedStyleRef,
} from '@/types/canvas';

interface PromptContinuationPayload {
  prompt: string;
  attachedName?: string | null;
  uploadedFiles?: File[];
  modelId?: string;
  modelLabel?: string;
  thinkingEffort?: DeepSeekThinkingEffort | 'off' | 'fast' | 'expert';
  webSearch?: boolean;
  generationMode?: GenerationAutonomy;
  styleRefs?: SelectedStyleRef[];
}

function inferModalityFromUpload(
  file: File,
  serverMediaType?: string | null,
): NodeModality {
  const srv = (serverMediaType || '').trim().toLowerCase();
  if (srv === 'video' || srv === 'audio' || srv === 'image' || srv === 'text') {
    return srv;
  }
  const mime = (file.type || '').toLowerCase();
  if (mime.startsWith('video/')) return 'video';
  if (mime.startsWith('audio/')) return 'audio';
  if (mime.startsWith('text/')) return 'text';
  const ext = file.name.toLowerCase().match(/\.([a-z0-9]+)$/)?.[1] ?? '';
  if (['mp4', 'mov', 'webm'].includes(ext)) return 'video';
  if (['mp3', 'wav', 'flac', 'm4a', 'ogg', 'aac'].includes(ext)) return 'audio';
  if (['txt', 'md', 'csv', 'json'].includes(ext)) return 'text';
  return 'image';
}

function resolveFallbackMimeType(file: File, modality: NodeModality): string {
  if (file.type) return file.type;
  const ext = file.name.toLowerCase().match(/\.([a-z0-9]+)$/)?.[1] ?? '';
  if (modality === 'video') {
    if (ext === 'mov') return 'video/quicktime';
    if (ext === 'webm') return 'video/webm';
    return 'video/mp4';
  }
  if (modality === 'audio') {
    if (ext === 'wav') return 'audio/wav';
    if (ext === 'flac') return 'audio/flac';
    if (ext === 'm4a') return 'audio/mp4';
    if (ext === 'ogg') return 'audio/ogg';
    if (ext === 'aac') return 'audio/aac';
    return 'audio/mpeg';
  }
  if (modality === 'text') return 'text/plain';
  return 'image/png';
}

/**
 * Create a clean Canvas (without fake duplicate nodes), enter the Agent Canvas Workspace,
 * and dispatch the prompt to the Reception Desk orchestrator over SSE.
 */
export async function continuePromptIntoCanvas(payload: PromptContinuationPayload): Promise<void> {
  const { createAndOpenCanvas } = useCanvasStore.getState();
  const {
    appendThreadMessage,
    setComposerBanner,
    startThreadStreaming,
    setLastSubmittedPrompt,
    setNodeRuntime,
  } = useRuntimeStore.getState();

  const trimmed = payload.prompt.trim();
  const firstFileName = payload.uploadedFiles?.[0]?.name || payload.attachedName || null;
  const submittedStyleRefs = Array.isArray(payload.styleRefs) ? payload.styleRefs.slice(0, 3) : [];
  const submittedStyleCardIds = submittedStyleRefs.map((s) => s.style_id);
  const submittedStyleTitles = submittedStyleRefs.map((s) => s.title);
  const finalPrompt =
    trimmed ||
    (firstFileName
      ? `基于参考素材「${firstFileName}」进行智能画布拆解与多模态生成`
      : submittedStyleTitles.length > 0
        ? `按「${submittedStyleTitles.join(' + ')}」风格策划并展开画布创作`
        : '');

  const created = await createAndOpenCanvas({
    title: '未命名画布',
    spaceType: 'personal',
    folderId: null,
    seedStarterNode: false,
  });

  if (useCanvasStore.getState().activeCanvasId !== created.id || !useAuthStore.getState().token) {
    return;
  }

  // Connect SSE from the beginning of the brand-new canvas stream instead of "$"
  setLatestStreamId('0-0');

  // Upload any pasted/dropped files onto the newly created canvas and bind them as selected refs
  const uploadedNodeIds: string[] = [];
  const wireAttachments: MessageAttachmentItem[] = [];
  const failedFileNames: string[] = [];
  let lastUploadError = '';
  if (payload.uploadedFiles && payload.uploadedFiles.length > 0) {
    for (let i = 0; i < payload.uploadedFiles.length; i += 1) {
      const file = payload.uploadedFiles[i];
      try {
        const asset = await uploadAssetApi(file, { spaceType: created.space_type });
        if (
          useCanvasStore.getState().activeCanvasId !== created.id ||
          !useAuthStore.getState().token
        ) {
          return;
        }
        const modality = inferModalityFromUpload(file, asset.media_type);
        const resolvedMime = resolveFallbackMimeType(file, modality);
        const curNodes = useCanvasStore.getState().nodes;
        const pos = findNonOverlappingPosition({ x: 220, y: 180 }, curNodes, i);
        const cleanTitle = file.name.replace(/\.[^.]+$/, '') || '参考素材';
        const newId = useCanvasStore.getState().addNode(modality, pos, {
          title: cleanTitle,
          executionMode: 'manual',
          params: { is_uploaded: true, source: 'upload' },
          output: buildUploadedNodeOutput(asset, {
            file,
            mimeType: resolvedMime,
            prompt: cleanTitle,
          }),
        });
        if (newId) {
          setNodeRuntime(newId, { status: 'done', progress: 100 });
          uploadedNodeIds.push(newId);
          wireAttachments.push({
            id: asset.id,
            name: file.name,
            url: asset.url,
            thumbnail_url: asset.thumbnail_url || asset.url,
            mime_type: resolvedMime,
            media_type: modality,
            node_id: newId,
          });
        }
      } catch (err) {
        if (
          useCanvasStore.getState().activeCanvasId !== created.id ||
          !useAuthStore.getState().token
        ) {
          return;
        }
        failedFileNames.push(file.name);
        lastUploadError = err instanceof Error ? err.message : '参考素材上传失败，请重新上传后再试';
      }
    }
  }

  if (
    payload.attachedName &&
    !(payload.uploadedFiles && payload.uploadedFiles.length > 0) &&
    failedFileNames.length === 0 &&
    !wireAttachments.some((att) => att.name === payload.attachedName) &&
    uploadedNodeIds.length === 0
  ) {
    wireAttachments.push({ name: payload.attachedName });
  }

  // Preserve the user's explicit Home composer choice for this newly started conversation
  const prefs = usePreferencesStore.getState();
  const pStatus = useRuntimeStore.getState().providerStatus;
  const isAllowedPayloadModel =
    payload.modelId === 'deepseek:deepseek-flash' ||
    payload.modelId === 'deepseek:deepseek-v4-pro' ||
    payload.modelId === 'volcengine:doubao-seed-evolving';
  let effectiveModelId: string | undefined = payload.modelId;
  let effectiveModelLabel: string | undefined = payload.modelLabel;
  if (
    isAllowedPayloadModel &&
    (!pStatus.loaded || isAgentProviderConfigured(payload.modelId, pStatus))
  ) {
    effectiveModelId = payload.modelId;
  } else if (
    pStatus.loaded &&
    payload.modelId &&
    !isAgentProviderConfigured(payload.modelId, pStatus)
  ) {
    effectiveModelId = prefs.agentModel;
    effectiveModelLabel =
      AGENT_MODEL_OPTIONS.find((m) => m.id === effectiveModelId)?.displayLabel ??
      AGENT_MODEL_OPTIONS.find((m) => m.id === effectiveModelId)?.label ??
      payload.modelLabel;
  }
  if (
    effectiveModelId === 'deepseek:deepseek-flash' ||
    effectiveModelId === 'deepseek:deepseek-v4-pro' ||
    effectiveModelId === 'volcengine:doubao-seed-evolving'
  ) {
    prefs.setAgentModel(effectiveModelId as AgentModelSpec);
  }
  if (
    payload.thinkingEffort === 'auto' ||
    payload.thinkingEffort === 'none' ||
    payload.thinkingEffort === 'low' ||
    payload.thinkingEffort === 'high' ||
    payload.thinkingEffort === 'max'
  ) {
    prefs.setAgentThinkingEffort(payload.thinkingEffort);
  }
  if (typeof payload.webSearch === 'boolean') {
    prefs.setAgentWebSearch(payload.webSearch);
  }
  const effectiveGenerationMode: GenerationAutonomy | undefined =
    payload.generationMode === 'smart' ||
    payload.generationMode === 'manual' ||
    payload.generationMode === 'auto'
      ? payload.generationMode
      : undefined;
  if (effectiveGenerationMode) {
    prefs.setGenerationMode(effectiveGenerationMode);
    if (useCanvasStore.getState().canvasSettings.generation_mode !== effectiveGenerationMode) {
      void useCanvasStore.getState().updateCanvasSettings({ generation_mode: effectiveGenerationMode });
    }
    if (useAuthStore.getState().user?.preferences?.generation_mode !== effectiveGenerationMode) {
      void syncUserGenerationModePreference(effectiveGenerationMode);
    }
  }

  if (payload.uploadedFiles?.length && uploadedNodeIds.length === 0 && !trimmed) {
    const warnMsg = lastUploadError || '参考素材上传失败，请重新上传后再试';
    useRuntimeStore.getState().showToast(warnMsg, 'warning');
    setComposerBanner({
      kind: 'error',
      text: warnMsg,
    });
    return;
  }

  if (failedFileNames.length > 0) {
    const partialWarn =
      failedFileNames.length === 1
        ? `「${failedFileNames[0]}」上传失败${lastUploadError ? `：${lastUploadError}` : ''}，已跳过该文件`
        : `${failedFileNames.length} 个参考素材上传失败（${failedFileNames.slice(0, 2).join('、')}${failedFileNames.length > 2 ? ' 等' : ''}），已跳过失败文件`;
    useRuntimeStore.getState().showToast(partialWarn, 'warning');
  }

  if (finalPrompt) {
    useCanvasStore.getState().setReceptionOpen(true, { persist: false });
    const receptionThreadId = created.threads[0]?.id ?? '';
    const tempMsgId = `msg_user_${Date.now()}_${Math.random().toString(36).slice(2, 6)}`;
    if (receptionThreadId) {
      appendThreadMessage(receptionThreadId, {
        id: tempMsgId,
        role: 'user',
        content: finalPrompt,
        isOptimistic: true,
        selectedNodeIds: uploadedNodeIds.length > 0 ? uploadedNodeIds : undefined,
        ...(submittedStyleRefs.length > 0
          ? {
              styleRefs: submittedStyleRefs,
              styleCardIds: submittedStyleCardIds,
              styleTitles: submittedStyleTitles,
            }
          : {}),
        attachments:
          wireAttachments.length > 0
            ? (wireAttachments as unknown as MessageAttachmentItem[])
            : undefined,
        createdAt: new Date().toISOString(),
      });
      startThreadStreaming(receptionThreadId, 'pending');
    }

    const firstUploadedNode = uploadedNodeIds[0]
      ? useCanvasStore.getState().nodes.find((n) => n.id === uploadedNodeIds[0])
      : undefined;
    useRuntimeStore.getState().setAgentCursor({
      x: firstUploadedNode ? firstUploadedNode.position.x + 16 : 240,
      y: firstUploadedNode ? firstUploadedNode.position.y - 14 : 180,
      label: '正在审视与构思…',
      color: '#5E63F0',
      updatedAt: Date.now(),
    });

    setLastSubmittedPrompt({
      text: finalPrompt,
      selectedNodeIds: uploadedNodeIds.length > 0 ? uploadedNodeIds : undefined,
      attachments: wireAttachments.length > 0 ? wireAttachments : undefined,
      ...(submittedStyleRefs.length > 0
        ? {
            styleRefs: submittedStyleRefs,
            styleCardIds: submittedStyleCardIds,
            styleTitles: submittedStyleTitles,
          }
        : {}),
    });

    setComposerBanner({
      kind: 'delivered',
      agentText: effectiveModelLabel
        ? `Agent (${effectiveModelLabel}) 已接收需求，正在规划画布任务...`
        : 'Agent 已接收需求，正在规划画布任务...',
    });

    try {
      if (uploadedNodeIds.length > 0) {
        await flushPendingNodeMutations(uploadedNodeIds);
        if (
          useCanvasStore.getState().activeCanvasId !== created.id ||
          !useAuthStore.getState().token
        ) {
          return;
        }
      }
      if (!getLatestStreamId()) {
        setLatestStreamId('0-0');
      }
      const resolvedGenMode =
        effectiveGenerationMode ??
        resolveEffectiveGenerationMode(
          useCanvasStore.getState().canvasSettings.generation_mode,
          useAuthStore.getState().user?.preferences?.generation_mode,
          usePreferencesStore.getState().generationMode,
        );
      const res = await triggerReceptionRun(created.id, finalPrompt, {
        model: effectiveModelId,
        thinkingEffort: payload.thinkingEffort,
        webSearch: payload.webSearch,
        generationMode: resolvedGenMode,
        selectedNodeIds: uploadedNodeIds,
        attachments: wireAttachments as unknown as Record<string, unknown>[],
        ...(submittedStyleCardIds.length > 0 ? { styleCardIds: submittedStyleCardIds } : {}),
      });
      if (
        useCanvasStore.getState().activeCanvasId !== created.id ||
        !useAuthStore.getState().token
      ) {
        return;
      }
      const targetTid = res.thread_id || receptionThreadId;
      if (res.thread_title && targetTid) {
        useCanvasStore.getState().updateThreadTitle(targetTid, res.thread_title);
      }
      if (res.message_id && targetTid) {
        useRuntimeStore.getState().reconcileUserMessageId(targetTid, tempMsgId, res.message_id);
      }
      if (res.status === 'queued') {
        if (targetTid) {
          useRuntimeStore.getState().clearThreadStreaming(targetTid, 'pending');
        }
      } else {
        if (targetTid && res.run_id) {
          startThreadStreaming(targetTid, res.run_id);
        }
        useRuntimeStore
          .getState()
          .setActiveRun(res.run_id, res.status, targetTid || undefined);
      }
    } catch (err) {
      if (
        useCanvasStore.getState().activeCanvasId !== created.id ||
        !useAuthStore.getState().token
      ) {
        return;
      }
      const errMsg = err instanceof Error ? err.message : '发送失败，请重试';
      if (receptionThreadId) {
        useRuntimeStore.getState().clearThreadStreaming(receptionThreadId);
      }
      setComposerBanner({
        kind: 'error',
        text: errMsg,
      });
      if (receptionThreadId) {
        appendThreadMessage(receptionThreadId, {
          id: `msg_init_err_${Date.now()}`,
          role: 'assistant',
          isError: true,
          content: errMsg,
          createdAt: new Date().toISOString(),
        });
      }
    }
  }
}
