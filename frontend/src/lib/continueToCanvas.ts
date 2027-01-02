import { waitForNodeWrites } from '@/store/canvasMutationQueue';
import { localeText } from '@/lib/localeText';
import { clearHomeDraft, draftKey } from '@/store/tabDrafts';
import { explicitRunScope } from '@/api/agentRuns';
import { getNavigationSeq, getSessionGeneration, useNavigationStore } from '@/store/useNavigationStore';
import { buildUploadedNodeOutput } from '@/api/library';
import { agentSetupHint } from '@/lib/agentSetup';
import { triggerReceptionRun } from '@/lib/api';
import { prepareImport, openImport, verifyReference, recoverAsset, importNode, saveImport, forgetImport } from './homeImport';
import {
  resolveEffectiveGenerationMode,
  syncUserGenerationModePreference,
} from '@/lib/generationModeSync';
import { useAuthStore } from '@/store/useAuthStore';
import { useCanvasStore } from '@/store/useCanvasStore';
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
  importOnly?: boolean;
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
let submittingSession: number | null = null;

export async function continuePromptIntoCanvas(payload: PromptContinuationPayload): Promise<void> {
  const session = getSessionGeneration();
  if (submittingSession === session) return;
  submittingSession = session;
  try {
    await submitHome(payload);
  } finally {
    if (submittingSession === session) submittingSession = null;
  }
}

async function submitHome(payload: PromptContinuationPayload) {
  const { createAndOpenCanvas } = useCanvasStore.getState();
  const {
    appendThreadMessage,
    setComposerBanner,
    startThreadStreaming,
    rememberPrompt,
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

  const effectiveModelId = payload.modelId || usePreferencesStore.getState().agentModel;
  const effectiveModelLabel = payload.modelLabel;
  const mediaTier = usePreferencesStore.getState().mediaQualityTier;
  const checkProvider = () => {
    const hint = agentSetupHint(effectiveModelId, useRuntimeStore.getState().providerStatus);
    if (hint) throw new Error(hint);
  };
  if (!payload.importOnly) checkProvider();
  const submissionSession = getSessionGeneration();
  const startNav = getNavigationSeq();
  const batch = await prepareImport(payload.uploadedFiles ?? [], Boolean(payload.importOnly),
    payload.importOnly ? [trimmed, submittedStyleCardIds] :
      [trimmed, submittedStyleCardIds, effectiveModelId, payload.thinkingEffort, payload.webSearch, payload.generationMode, mediaTier]);
  if (startNav !== getNavigationSeq() || submissionSession !== getSessionGeneration()) return;
  const resuming = !!batch?.canvas;
  const created = batch?.canvas ? await openImport(batch) : await createAndOpenCanvas({
    title: '未命名画布',
    spaceType: 'personal',
    folderId: null,
    seedStarterNode: false,
  });

  const navigation = getNavigationSeq();
  const outsideSession = () =>
    navigation !== getNavigationSeq() ||
    useNavigationStore.getState().currentView !== 'canvas' ||
    submissionSession !== getSessionGeneration() ||
    useCanvasStore.getState().activeCanvasId !== created.id ||
    (batch !== null && useCanvasStore.getState().activeSpaceType !== 'personal') ||
    !useAuthStore.getState().token || !useCanvasStore.getState().canEditActiveCanvas;
  if (batch && !resuming && submissionSession === getSessionGeneration()) {
    batch.canvas = created.id;
    batch.thread = created.threads[0]?.id ?? '';
    saveImport(batch);
  }
  if (outsideSession()) return;

  // Connect SSE from the beginning of the brand-new canvas stream instead of "$"
  if (!resuming) setLatestStreamId('0-0');

  // Upload any pasted/dropped files onto the newly created canvas and bind them as selected refs
  const uploadedNodeIds: string[] = [];
  const wireAttachments: MessageAttachmentItem[] = [];
  const failedFileNames: string[] = [];
  if (batch && payload.uploadedFiles) {
    for (let i = 0; i < payload.uploadedFiles.length; i += 1) {
      const file = payload.uploadedFiles[i];
      try {
        const item = batch.items[i];
        if (outsideSession()) return;
        const asset = await recoverAsset(batch, item, file, () => !outsideSession());
        if (outsideSession()) return;
        const modality = inferModalityFromUpload(file, asset.media_type);
        const resolvedMime = resolveFallbackMimeType(file, modality);
        const cleanTitle = file.name.replace(/\.[^.]+$/, '') || '参考素材';
        const present = verifyReference(item);
        const newId = present ? importNode(item) : useCanvasStore.getState().addNode(modality, { x: 220, y: 180 }, {
          title: cleanTitle,
          executionMode: 'manual',
          params: { is_uploaded: true, source: 'upload' },
          output: buildUploadedNodeOutput(asset, {
            file,
            mimeType: resolvedMime,
            prompt: cleanTitle,
          }),
        }, importNode(item));
        if (!newId) throw new Error('无法将素材加入画布');
        if (!present) {
          await waitForNodeWrites([newId]);
          if (outsideSession()) return;
          setNodeRuntime(newId, { status: 'done', progress: 100 });
        }
        if (!verifyReference(item)) throw new Error('等待确认节点写入');
        item.saved = true;
        saveImport(batch);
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
      } catch {
        if (outsideSession()) return;
        failedFileNames.push(file.name);
      }
    }
  }

  if (outsideSession()) return;
  const live = useCanvasStore.getState();
  if (failedFileNames.length || !live.canEditActiveCanvas ||
      uploadedNodeIds.some(id => !live.nodes.some(n => n.id === id && !n.hidden))) {
    const warning = localeText(usePreferencesStore.getState().locale,
      '素材未全部保存到画布，已保留首页草稿，未发送给 Agent',
      '素材未全部儲存到畫布，已保留首頁草稿，未傳給 Agent',
      'Some files could not be saved. Your home draft is preserved. Nothing was sent to the Agent.');
    useRuntimeStore.getState().showToast([warning, ...failedFileNames.slice(0, 2)].join(' · '), 'warning');
    return;
  }

  if (
    payload.attachedName &&
    !(payload.uploadedFiles && payload.uploadedFiles.length > 0) &&
    !wireAttachments.some((att) => att.name === payload.attachedName) &&
    uploadedNodeIds.length === 0
  ) {
    wireAttachments.push({ name: payload.attachedName });
  }

  if (batch) batch.items.forEach(verifyReference);
  if (payload.importOnly) {
    if (uploadedNodeIds.length) {
      forgetImport();
      useRuntimeStore.getState().requestViewportFocus({ nodeIds: uploadedNodeIds, ts: Date.now() });
      useCanvasStore.getState().setReceptionOpen(false, { persist: false });
      if (!trimmed && !submittedStyleRefs.length) clearHomeDraft(draftKey('home'));
    }
    return;
  }

  // Preserve the user's explicit Home composer choice for this newly started conversation
  const prefs = usePreferencesStore.getState();
  checkProvider();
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

    const scope = explicitRunScope(uploadedNodeIds);
    rememberPrompt({
      canvasId: created.id, threadId: receptionThreadId, launchId: tempMsgId,
      text: finalPrompt,
      ...scope,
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
        ...(batch ? { threadId: batch.thread, homeImport: true } : {}),
        mediaTier,
        beforeSend: () => {
          if (outsideSession()) throw new Error('已离开画布');
          checkProvider();
          if (batch) {
            batch.items.forEach(verifyReference);
            batch.sending = true;
            saveImport(batch);
          }
        },
        model: effectiveModelId,
        thinkingEffort: payload.thinkingEffort,
        webSearch: payload.webSearch,
        generationMode: resolvedGenMode,
        ...scope,
        attachments: wireAttachments as unknown as Record<string, unknown>[],
        ...(submittedStyleCardIds.length > 0 ? { styleCardIds: submittedStyleCardIds } : {}),
      });
      if (outsideSession()) return;
      if (batch) forgetImport();
      clearHomeDraft(draftKey('home'));
      useRuntimeStore.getState().bindPromptRun(tempMsgId, res);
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
      if (outsideSession()) return;
      // A definite refusal leaves the original batch resumable. On a lost or
      // ambiguous response keep it locked until the user checks the original canvas.
      if (batch?.sending && [400, 403, 404, 409, 422].includes((err as { status?: number })?.status ?? 0)) {
        batch.sending = false;
        saveImport(batch);
      }
      const reason = err instanceof Error ? err.message : '发送失败';
      const locale = usePreferencesStore.getState().locale;
      const errMsg = !batch ? reason : batch.sending
        ? localeText(locale, '提交结果待核对，请先查看当前对话', '提交結果待確認，請先查看目前對話', 'Check this conversation before submitting again.')
        : reason + ' · ' + localeText(locale, '请回首页继续导入', '請回首頁繼續匯入', 'Resume the import from Home.');
      if (receptionThreadId) {
        useRuntimeStore.getState().clearThreadStreaming(receptionThreadId);
      }
      setComposerBanner({
        kind: 'error',
        ...(!batch ? { retry: { launchId: tempMsgId } } : {}),
        text: errMsg,
      });
      if (receptionThreadId) {
        appendThreadMessage(receptionThreadId, {
          id: `msg_init_err_${Date.now()}`,
          role: 'assistant',
          isError: true,
          retryFromHome: Boolean(batch),
          launchId: tempMsgId,
          content: errMsg,
          createdAt: new Date().toISOString(),
        });
      }
    }
  }
}
