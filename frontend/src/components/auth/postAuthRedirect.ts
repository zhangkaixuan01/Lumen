import { agentSetupHint } from '@/lib/agentSetup';
import { draftKey, saveDraft, setHomeFiles } from '@/store/tabDrafts';
import { fetchProviderSettingsApi, mapProviderSettingsToRuntimeStatus } from '@/lib/api';
import { captureProviderSession } from '@/api/settings';
import { useAuthStore } from '@/store/useAuthStore';
import { useNavigationStore } from '@/store/useNavigationStore';
import { type AgentModelSpec, usePreferencesStore } from '@/store/usePreferencesStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';

export interface ContinueAfterAuthOptions {
  untitledCanvasTitle?: string;
  createFailedToast?: string;
  /**
   * When true and no pendingIntent is queued, only navigate to Home if the current
   * view is `'auth'` (or hash is `#login`/`#register`), preserving already-active
   * views such as `'workspace'`, `'audit'`, `'shared'`, or `'canvas'`.
   */
  fallbackIfAuthOnly?: boolean;
}

/**
 * Shared post-authentication continuation flow used by both `AuthPage` (normal sign-in)
 * and `ForceChangePasswordModal` (after clearing `must_change_password`).
 */
export async function continueAfterAuth(opts: ContinueAfterAuthOptions = {}): Promise<void> {
  const current = captureProviderSession();
  if (!current()) return;
  const untitledCanvasTitle = opts.untitledCanvasTitle || '未命名画布';
  const createFailedToast = opts.createFailedToast || '创建画布失败，请重试';

  const { consumePendingIntent } = useAuthStore.getState();
  const {
    enterWorkspace,
    enterAudit,
    enterAdminEvals,
    enterSharedCanvas,
    openCanvasInWorkspace,
    createAndOpenCanvas,
    goHome,
  } = useNavigationStore.getState();

  try {
    const intent = consumePendingIntent();
    if (intent?.type === 'submit_prompt') {
      const homeKey = draftKey('home');
      const { uploadedFiles = [] } = intent;
      setHomeFiles(homeKey, uploadedFiles);
      if (intent.restored) {
        // setSession has already transferred the verified text and file names. Do not
        // re-create an expired draft or start uploads, provider checks, or a run here.
        goHome();
        return;
      }
      saveDraft(homeKey, {
        prompt: intent.prompt, fileNames: uploadedFiles.map(file => file.name),
        importOnly: intent.importOnly, generationMode: intent.generationMode, modelId: intent.modelId,
        thinkingEffort: intent.thinkingEffort, webSearch: intent.webSearch, styleRefs: intent.styleRefs,
      });
      const runPromptContinuation = async () => {
        const { continuePromptIntoCanvas } = await import('@/lib/continueToCanvas');
        if (!current()) return;
        await continuePromptIntoCanvas({
          prompt: intent.prompt,
          importOnly: intent.importOnly,
          attachedName: intent.attachedName,
          uploadedFiles: intent.uploadedFiles,
          modelId: intent.modelId,
          modelLabel: intent.modelLabel,
          thinkingEffort: intent.thinkingEffort,
          webSearch: intent.webSearch,
          generationMode: intent.generationMode,
          styleRefs: intent.styleRefs,
        });
      };

      if (intent.importOnly) {
        await runPromptContinuation();
        return;
      }
      if (
        intent.modelId === 'deepseek:deepseek-flash' ||
        intent.modelId === 'deepseek:deepseek-v4-pro' ||
        intent.modelId === 'volcengine:doubao-seed-evolving'
      ) {
        usePreferencesStore.getState().setAgentModel(intent.modelId as AgentModelSpec);
      }
      const targetAgentModel = intent.modelId || usePreferencesStore.getState().agentModel;
      let setupHint: string;
      try {
        const prov = await fetchProviderSettingsApi();
        if (!current()) return;
        const mapped = mapProviderSettingsToRuntimeStatus(prov);
        useRuntimeStore.getState().setProviderStatus(mapped);
        setupHint = agentSetupHint(targetAgentModel, mapped);
      } catch {
        if (!current()) return;
        setupHint = agentSetupHint(targetAgentModel);
      }

      if (setupHint) {
        useRuntimeStore.getState().setPendingByokAction(async () => {
          try {
            await runPromptContinuation();
          } catch (err) {
            if (!current()) return;
            useRuntimeStore
              .getState()
              .showToast(
                err instanceof Error ? err.message : createFailedToast,
                'warning',
              );
          }
        });
        goHome();
        useRuntimeStore.getState().showToast(setupHint, 'info');
        useRuntimeStore.getState().openSettingsModal(true, 'providers');
      } else {
        await runPromptContinuation();
      }
    } else if (intent?.type === 'open_share') {
      enterSharedCanvas(intent.canvasId);
    } else if (intent?.type === 'enter_workspace') {
      enterWorkspace();
    } else if (intent?.type === 'enter_audit') {
      enterAudit();
    } else if (intent?.type === 'enter_admin_evals') {
      const currentUser = useAuthStore.getState().user;
      if (currentUser?.is_admin) {
        const rawHash = intent.hash || '';
        const qIdx = rawHash.indexOf('?');
        const query = qIdx >= 0 ? rawHash.slice(qIdx) : undefined;
        enterAdminEvals(query);
      } else {
        if (typeof window !== 'undefined') {
          window.history.replaceState(null, '', '#workspace');
        }
        enterWorkspace();
        useRuntimeStore.getState().showToast('仅超级管理员可访问 Agent 评测中心', 'warning');
      }
    } else if (intent?.type === 'enter_canvas') {
      if (intent.canvasId) {
        // An internal review link never authorizes creating a replacement on a read error.
        await openCanvasInWorkspace(intent.canvasId);
      } else {
        await createAndOpenCanvas({
          title: untitledCanvasTitle,
          spaceType: 'personal',
          folderId: null,
        });
      }
    } else {
      const curView = useNavigationStore.getState().currentView;
      const curHash = typeof window !== 'undefined' ? window.location.hash : '';
      if (
        !opts.fallbackIfAuthOnly ||
        curView === 'auth' ||
        curHash === '#login' ||
        curHash === '#register'
      ) {
        goHome();
      }
    }
  } catch (err) {
    if (!current()) return;
    useRuntimeStore
      .getState()
      .showToast(err instanceof Error ? err.message : createFailedToast, 'warning');
    goHome();
  }
}
