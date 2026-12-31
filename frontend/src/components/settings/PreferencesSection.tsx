import { labelFor } from '@/lib/profileLabels';
import { generationChoices } from '@/config/agentPreferences';
import { useCallback, useEffect, useMemo, useState } from 'react';
import { Brain, Monitor, Moon, Sun, X } from 'lucide-react';
import { currentSessionToken } from '@/api/client';
import {
  AGENT_MODEL_OPTIONS,
  type AgentModelSpec,
  isAgentProviderConfigured,
  isVolcengineAgentModel,
} from '@/config/agentPreferences';
import { HelpTip, Input, SegmentedControl, type SegmentedOption, Switch, Textarea } from '@/components/ui';
import { updateUserPreferencesApi } from '@/lib/api';
import { bumpGenerationModePrefSeq, resolveEffectiveGenerationMode } from '@/lib/generationModeSync';
import { LOCALE_OPTIONS, useI18n } from '@/lib/i18n';
import { useAuthStore } from '@/store/useAuthStore';
import { useCanvasStore } from '@/store/useCanvasStore';
import {
  AGENT_THINKING_OPTIONS,
  type DeepSeekThinkingEffort,
  type LocaleCode,
  MEDIA_QUALITY_TIER_OPTIONS,
  type MediaQualityTier,
  type ThemeMode,
  usePreferencesStore,
} from '@/store/usePreferencesStore';
import { type SettingsSection, useRuntimeStore } from '@/store/useRuntimeStore';
import type { GenerationAutonomy, MemoryScope } from '@/types/canvas';
import { PANEL_CLS, FieldBlock } from './SettingsFields';

/* ==========================================================================
   Section 2: 偏好
   ========================================================================== */
function resolveSavedThinking(val: unknown): DeepSeekThinkingEffort {
  return val === 'auto' || val === 'none' || val === 'low' || val === 'high' || val === 'max'
    ? val
    : 'auto';
}

// A background /me or profile response may change preferences while this
// panel is open. Untouched controls follow it and never become pending edits.
function usePreferenceField<T extends string | boolean>(saved: T, scope: string | null) {
  const [draft, setDraft] = useState<T>();
  useEffect(() => setDraft(undefined), [scope]);
  useEffect(() => {
    if (draft === saved) setDraft(undefined);
  }, [draft, saved]);
  return [draft ?? saved, setDraft] as const;
}

export function PreferencesSection({
  open,
  registerSave,
  onDirtyChange,
  onSubmitEnter,
  onNavigateSection,
}: {
  open: boolean;
  registerSave: (fn: (() => Promise<void>) | null) => void;
  onDirtyChange: (dirty: boolean) => void;
  onSubmitEnter: () => void;
  onNavigateSection: (
    targetSection: SettingsSection,
    memoryScope?: MemoryScope | null,
  ) => Promise<void>;
}) {
  const user = useAuthStore((s) => s.user);
  const token = useAuthStore((s) => s.token);
  const setSession = useAuthStore((s) => s.setSession);
  const activeCanvasId = useCanvasStore((s) => s.activeCanvasId);
  const currentView = useCanvasStore((s) => s.currentView);
  const canEditActiveCanvas = useCanvasStore((s) => s.canEditActiveCanvas);
  const canvasGenMode = useCanvasStore((s) => s.canvasSettings.generation_mode);
  const updateCanvasSettings = useCanvasStore((s) => s.updateCanvasSettings);

  const canSyncCanvasGenMode = Boolean(
    activeCanvasId && currentView === 'canvas' && canEditActiveCanvas,
  );

  const themeMode = usePreferencesStore((s) => s.themeMode);
  const setThemeMode = usePreferencesStore((s) => s.setThemeMode);
  const agentModel = usePreferencesStore((s) => s.agentModel);
  const setAgentModel = usePreferencesStore((s) => s.setAgentModel);
  const setAgentThinkingEffort = usePreferencesStore((s) => s.setAgentThinkingEffort);
  const currentMediaTier = usePreferencesStore((s) => s.mediaQualityTier);
  const setMediaQualityTier = usePreferencesStore((s) => s.setMediaQualityTier);
  const prefGenMode = usePreferencesStore((s) => s.generationMode);
  const setPrefGenerationMode = usePreferencesStore((s) => s.setGenerationMode);
  const providerStatus = useRuntimeStore((s) => s.providerStatus);
  const { locale, setLocale, t } = useI18n();

  const normalizeBudgetPref = (val: unknown): string =>
    typeof val === 'number' && Number.isFinite(val) && val > 0 ? String(val) : '';

  const savedInstructions = user?.preferences?.custom_instructions ?? '';
  const savedGenMode: GenerationAutonomy = resolveEffectiveGenerationMode(
    undefined,
    user?.preferences?.generation_mode,
    prefGenMode,
  );
  const savedMediaTier: MediaQualityTier =
    user?.preferences?.media_tier === 'economy' ||
    user?.preferences?.media_tier === 'quality' ||
    user?.preferences?.media_tier === 'auto'
      ? user.preferences.media_tier
      : currentMediaTier;
  const savedThinking = resolveSavedThinking(user?.preferences?.agent_thinking_effort);
  const savedBudget = normalizeBudgetPref(user?.preferences?.agent_budget_cny);
  const savedLearnHabits = user?.preferences?.learn_from_generations ?? true;
  const savedWatermark = Boolean(user?.preferences?.ai_watermark);

  const scope = open ? user?.id ?? '' : null;
  const [instructions, setInstructions] = usePreferenceField<string>(savedInstructions, scope);
  const [genMode, setDraftMode] = usePreferenceField<GenerationAutonomy>(savedGenMode, scope);
  const [mediaTier, setMediaTier] = usePreferenceField<MediaQualityTier>(savedMediaTier, scope);
  const [defaultThinking, setDefaultThinking] = usePreferenceField<DeepSeekThinkingEffort>(savedThinking, scope);
  const [budgetInput, setBudgetInput] = usePreferenceField<string>(savedBudget, scope);
  const [learnHabits, setLearnHabits] = usePreferenceField<boolean>(savedLearnHabits, scope);
  const [watermark, setWatermark] = usePreferenceField<boolean>(savedWatermark, scope);
  const [pendingSync, setPendingSync] = useState<{ id: string; mode: GenerationAutonomy } | null>(null);
  const retrySync = canSyncCanvasGenMode && pendingSync?.id === activeCanvasId &&
    pendingSync?.mode === genMode && canvasGenMode !== genMode;
  useEffect(() => setPendingSync(null), [scope]);

  const patch = useMemo(() => ({
    ...(instructions !== savedInstructions && { custom_instructions: instructions }),
    ...(genMode !== savedGenMode && { generation_mode: genMode }),
    ...(mediaTier !== savedMediaTier && { media_tier: mediaTier }),
    ...(defaultThinking !== savedThinking && { agent_thinking_effort: defaultThinking }),
    ...(learnHabits !== savedLearnHabits && { learn_from_generations: learnHabits }),
    ...(watermark !== savedWatermark && { ai_watermark: watermark }),
  }), [
    instructions, savedInstructions, genMode, savedGenMode, mediaTier, savedMediaTier,
    defaultThinking, savedThinking, learnHabits, savedLearnHabits, watermark, savedWatermark,
  ]);
  const budgetChanged = budgetInput.trim() !== savedBudget;
  const hasAccountChanges = budgetChanged || Object.keys(patch).length > 0;
  const isDirty = hasAccountChanges || retrySync;

  useEffect(() => {
    onDirtyChange(isDirty);
    return () => onDirtyChange(false);
  }, [isDirty, onDirtyChange]);

  const save = useCallback(async () => {
    const trimmedBudget = budgetInput.trim();
    let parsedBudget: number | null = null;
    if (budgetChanged && trimmedBudget !== '') {
      const num = Number(trimmedBudget);
      if (!Number.isFinite(num) || num <= 0) {
        throw new Error(labelFor("单次任务预算上限需大于 0 元，或留空表示不限"));
      }
      if (num > 100000) {
        throw new Error(labelFor("单次任务预算上限不能超过 100,000 元"));
      }
      parsedBudget = Math.round(num * 100) / 100;
    }

    if (token && hasAccountChanges) {
      if (patch.generation_mode) bumpGenerationModePrefSeq();
      const updated = await updateUserPreferencesApi({
        ...patch,
        ...(budgetChanged && { agent_budget_cny: parsedBudget }),
      });
      if (currentSessionToken() !== token || updated.id !== user?.id) return;
      setSession(token, updated);
      if (budgetChanged) setBudgetInput(parsedBudget !== null ? String(parsedBudget) : '');
    }
    if (patch.agent_thinking_effort) setAgentThinkingEffort(patch.agent_thinking_effort);
    if (patch.media_tier) setMediaQualityTier(patch.media_tier);
    if (patch.generation_mode) {
      setPrefGenerationMode(genMode);
      setDraftMode(undefined);
    }
    if ((patch.generation_mode || retrySync) && canSyncCanvasGenMode && activeCanvasId) {
      const current = useCanvasStore.getState();
      if (current.activeCanvasId !== activeCanvasId || current.currentView !== 'canvas' ||
          !current.canEditActiveCanvas) {
        throw new Error(labelFor("个人默认已保存。当前画布或编辑权限已变更，未同步画布。"));
      }
      if (current.canvasSettings.generation_mode !== genMode) {
        setPendingSync({ id: activeCanvasId, mode: genMode });
        const ok = await updateCanvasSettings({ generation_mode: genMode });
        if (!ok) throw new Error(labelFor("个人默认已保存，同步当前画布生成方式失败，请重试"));
      }
      setPendingSync(null);
    }
  }, [
    activeCanvasId, canSyncCanvasGenMode, patch, retrySync, budgetChanged, hasAccountChanges,
    setBudgetInput, setDraftMode, budgetInput, updateCanvasSettings, genMode, token, user?.id, setSession,
    setAgentThinkingEffort, setMediaQualityTier, setPrefGenerationMode,
  ]);

  useEffect(() => {
    registerSave(save);
    return () => registerSave(null);
  }, [registerSave, save]);

  const localeOptions = useMemo<SegmentedOption<LocaleCode>[]>(
    () => LOCALE_OPTIONS.map((opt) => ({ value: opt.code, label: opt.label })),
    [],
  );

  const themeOptions = useMemo<SegmentedOption<ThemeMode>[]>(
    () => [
      { value: 'system', label: t.userMenu.themeSystem, icon: <Monitor className="h-3.5 w-3.5" /> },
      { value: 'light', label: t.userMenu.themeLight, icon: <Sun className="h-3.5 w-3.5" /> },
      { value: 'dark', label: t.userMenu.themeDark, icon: <Moon className="h-3.5 w-3.5" /> },
    ],
    [t.userMenu.themeSystem, t.userMenu.themeLight, t.userMenu.themeDark],
  );

  const thinkingOptions = useMemo<SegmentedOption<DeepSeekThinkingEffort>[]>(
    () =>
      AGENT_THINKING_OPTIONS.map((opt) => ({
        value: opt.id,
        label: opt.id === 'auto' ? labelFor('自适应')
          : locale === 'en' ? opt.labelEn : locale === 'zh-TW' ? opt.labelTw : opt.label,
        title: locale === 'en' ? opt.descEn : locale === 'zh-TW' ? opt.descTw : opt.desc,
      })),
    [locale],
  );

  const GEN_MODE_OPTIONS = generationChoices(locale);
  const mediaTierOptions = useMemo<SegmentedOption<MediaQualityTier>[]>(
    () =>
      MEDIA_QUALITY_TIER_OPTIONS.map((opt) => ({
        value: opt.id,
        label: locale === 'en' ? opt.labelEn : locale === 'zh-TW' ? opt.labelTw : opt.label,
        title: locale === 'en' ? opt.descEn : locale === 'zh-TW' ? opt.descTw : opt.desc,
      })),
    [locale],
  );

  const agentModelOptions = useMemo<SegmentedOption<AgentModelSpec>[]>(
    () =>
      AGENT_MODEL_OPTIONS.map((opt) => ({
        value: opt.id,
        label: opt.shortLabel,
        title: locale === 'en' ? opt.descEn : locale === 'zh-TW' ? opt.descTw : opt.desc,
      })),
    [locale],
  );

  const selectedAgentBrainUnconfigured =
    providerStatus.loaded && !isAgentProviderConfigured(agentModel, providerStatus);

  return (
    <div className="grid grid-cols-1 gap-5 md:grid-cols-2">
      {/* Left Column: Appearance + Global Creative Instructions */}
      <div className="flex flex-col gap-5">
        {/* Card 1: 界面与外观 */}
        <div className={PANEL_CLS}>
          <div className="mb-3.5 text-[14px] font-semibold text-fg">{labelFor("界面与外观")}</div>

          <FieldBlock label={labelFor("界面语言")}>
            <SegmentedControl
              kind="radio"
              ariaLabel={labelFor("界面语言")}
              fullWidth
              value={locale}
              onChange={setLocale}
              options={localeOptions}
            />
          </FieldBlock>

          <FieldBlock label={labelFor("外观主题")} className="mt-3.5">
            <SegmentedControl
              kind="radio"
              ariaLabel={labelFor("外观主题")}
              fullWidth
              value={themeMode}
              onChange={setThemeMode}
              options={themeOptions}
            />
          </FieldBlock>
        </div>

        {/* Card 3: 全局创作指令 */}
        <div className={`${PANEL_CLS} flex flex-1 flex-col`}>
          <div className="mb-3 flex items-center justify-between gap-2">
            <span className="text-[14px] font-semibold text-fg">{labelFor("全局创作指令")}</span>
            <span className="font-mono text-[11px] text-fg-faint tabular-nums">
              {instructions.length} / 8000
            </span>
          </div>
          <Textarea
            value={instructions}
            maxLength={8000}
            rows={5}
            onChange={(e) => setInstructions(e.target.value)}
            placeholder={labelFor("例如，等我确认分镜后再生成视频")}
            className="flex-1 resize-none"
          />
          <div className="mt-3 flex items-center justify-between">
            <button
              type="button"
              onClick={() => void onNavigateSection('memory', 'user')}
              className="inline-flex items-center gap-1.5 text-[12px] font-medium text-accent hover:text-accent-hover cursor-pointer"
            >
              <Brain className="h-3.5 w-3.5" />
              <span>{labelFor("管理结构化个人记忆 →")}</span>
            </button>
          </div>
        </div>
      </div>

      {/* Right Column: Card 2: Agent 生成与思考策略 */}
      <div className={`${PANEL_CLS} flex flex-col justify-between`}>
        <div>
          <div className="mb-3.5 text-[14px] font-semibold text-fg">{labelFor("Agent 生成与思考策略")}</div>

          <FieldBlock
            label={
              <span className="inline-flex items-center gap-1.5">
                <span>{labelFor("Agent 主脑模型")}</span>
              </span>
            }
            className="mb-4"
            hint={
              selectedAgentBrainUnconfigured ? (
                <span className="inline-flex flex-wrap items-center gap-1.5 text-warn">
                  <span>
                    {isVolcengineAgentModel(agentModel)
                      ? labelFor("当前尚未配置火山方舟 API Key")
                      : labelFor("当前尚未配置 DeepSeek API Key")}
                  </span>
                  <button
                    type="button"
                    onClick={() => void onNavigateSection('providers')}
                    className="font-medium underline underline-offset-2 hover:opacity-85 cursor-pointer"
                  >
                    {labelFor("前往配置 →")}
                  </button>
                </span>
              ) : undefined
            }
          >
            <SegmentedControl
              kind="radio"
              ariaLabel={labelFor("Agent 主脑模型")}
              size="sm"
              fullWidth
              value={agentModel}
              onChange={setAgentModel}
              options={agentModelOptions}
            />
          </FieldBlock>

          <FieldBlock
            label={
              <span className="inline-flex items-center gap-1.5">
                <span>{labelFor("默认生成方式")}</span>
                <HelpTip label={labelFor("确认后生成会先展示任务和估价。只写参数需要手动生成。自动生成可能直接产生费用。")} />
              </span>
            }
            meta={canSyncCanvasGenMode ? (
              <>{labelFor("更改后同步至当前画布")}{canvasGenMode && labelFor("（当前：") + GEN_MODE_OPTIONS.find(
                (item) => item.value === canvasGenMode,
              )?.label + '）'}</>
            ) : undefined}
          >
            <SegmentedControl
              kind="radio"
              ariaLabel={labelFor("默认生成方式")}
              fullWidth
              value={genMode}
              onChange={setDraftMode}
              options={GEN_MODE_OPTIONS}
            />
          </FieldBlock>

          <FieldBlock
            label={
              <span className="inline-flex items-center gap-1.5">
                <span>{labelFor("默认选模策略")}</span>
                <HelpTip label={labelFor("智能选择按任务分配模型。优先省钱用 Flash，优先质量用旗舰模型。")} />
              </span>
            }
            className="mt-4"
          >
            <SegmentedControl
              kind="radio"
              ariaLabel={labelFor("默认选模策略")}
              fullWidth
              value={mediaTier}
              onChange={setMediaTier}
              options={mediaTierOptions}
            />
          </FieldBlock>

          <FieldBlock
            label={
              <span className="inline-flex items-center gap-1.5">
                <span>{labelFor("默认思考强度")}</span>
                <HelpTip label={labelFor("自适应按任务调整思考深度，也可关闭或选择固定档位。")} />
              </span>
            }
            className="mt-4"
          >
            <SegmentedControl
              kind="radio"
              ariaLabel={labelFor("默认思考强度")}
              size="sm"
              fullWidth
              value={defaultThinking}
              onChange={setDefaultThinking}
              options={thinkingOptions}
            />
          </FieldBlock>

          <FieldBlock
            label={
              <span className="inline-flex items-center gap-1.5">
                <span>{labelFor("单次任务预算上限（元）")}</span>
                <HelpTip label={labelFor("单轮费用达到预算的 80% 时提醒")} />
              </span>
            }
            className="mt-4"
          >
            <div className="relative">
              <span className="pointer-events-none absolute top-1/2 left-3 -translate-y-1/2 font-mono text-[13px] text-fg-faint">
                ¥
              </span>
              <Input
                type="number"
                min="0.5"
                max="100000"
                step="0.5"
                inputMode="decimal"
                value={budgetInput}
                onChange={(e) => setBudgetInput(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === 'Enter' && !e.nativeEvent.isComposing) {
                    e.preventDefault();
                    onSubmitEnter();
                  }
                }}
                placeholder={labelFor("不限（0.5 ~ 100,000）")}
                className="pl-7 pr-8 font-mono tabular-nums"
              />
              {budgetInput.trim() !== '' && (
                <button
                  type="button"
                  title={labelFor("清空为不限")}
                  onClick={() => setBudgetInput('')}
                  className="absolute top-1/2 right-1.5 -translate-y-1/2 rounded-[6px] p-1 text-fg-faint hover:bg-hover hover:text-fg cursor-pointer"
                >
                  <X className="h-3.5 w-3.5" />
                </button>
              )}
            </div>
          </FieldBlock>
        </div>

        <div>
          <div className="my-4 h-px bg-line" />

          <div className="space-y-3.5">
            <div className="flex items-center justify-between gap-4">
              <div className="inline-flex items-center gap-1.5 text-[13px] font-medium text-fg">
                <span>{labelFor("沉淀创作习惯")}</span>
                <HelpTip label={labelFor("自动将高频确认的画风与规格记入个人记忆")} />
              </div>
              <Switch
                checked={learnHabits}
                onChange={setLearnHabits}
                ariaLabel={labelFor("沉淀创作习惯")}
              />
            </div>

            <div className="flex items-center justify-between gap-4">
              <div className="text-[13px] font-medium text-fg">{labelFor("附加 AI 水印")}</div>
              <Switch
                checked={watermark}
                onChange={setWatermark}
                ariaLabel={labelFor("附加 AI 水印")}
              />
            </div>
          </div>
        </div>
      </div>
    </div>
  );
}
