import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Brain, Monitor, Moon, Sun, X } from 'lucide-react';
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
const GEN_MODE_HINTS: Record<GenerationAutonomy, string> = {
  smart: 'Agent 搭好节点与提示词后先弹勾选确认卡，可自由选择全部、部分或单个节点生成（默认）',
  manual: 'Agent 只建节点并写好提示词与参数，完全由你在画布节点上逐个点击生成',
  auto: '跳过确认卡，全流程自动拆解、生成并串联画布节点推进到底',
};

const GEN_MODE_OPTIONS: readonly SegmentedOption<GenerationAutonomy>[] = [
  { value: 'smart', label: '生成前确认', title: GEN_MODE_HINTS.smart },
  { value: 'manual', label: '仅写参数', title: GEN_MODE_HINTS.manual },
  { value: 'auto', label: '全自动', title: GEN_MODE_HINTS.auto },
];

function resolveSavedThinking(val: unknown): DeepSeekThinkingEffort {
  return val === 'auto' || val === 'none' || val === 'low' || val === 'high' || val === 'max'
    ? val
    : 'auto';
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
    canSyncCanvasGenMode ? canvasGenMode : undefined,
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

  const [instructions, setInstructions] = useState(savedInstructions);
  const [genMode, setGenMode] = useState<GenerationAutonomy>(savedGenMode);
  const [mediaTier, setMediaTier] = useState<MediaQualityTier>(savedMediaTier);
  const [defaultThinking, setDefaultThinking] = useState<DeepSeekThinkingEffort>(savedThinking);
  const [budgetInput, setBudgetInput] = useState(savedBudget);
  const [learnHabits, setLearnHabits] = useState(savedLearnHabits);
  const [watermark, setWatermark] = useState(savedWatermark);

  const prevOpenRef = useRef<boolean>(open);
  const prevUserIdRef = useRef<string | undefined>(user?.id);
  const prevSavedGenModeRef = useRef<GenerationAutonomy>(savedGenMode);
  const prevSavedMediaTierRef = useRef<MediaQualityTier>(savedMediaTier);
  const isSavingRef = useRef(false);

  // Reset all form fields only when the modal transitions to open or the signed-in user changes
  useEffect(() => {
    const openedNow = !prevOpenRef.current && open;
    const userChanged = prevUserIdRef.current !== user?.id;
    prevOpenRef.current = open;
    prevUserIdRef.current = user?.id;
    if (!openedNow && !userChanged) return;
    setInstructions(savedInstructions);
    setGenMode(savedGenMode);
    setMediaTier(savedMediaTier);
    setDefaultThinking(savedThinking);
    setBudgetInput(savedBudget);
    setLearnHabits(savedLearnHabits);
    setWatermark(savedWatermark);
    prevSavedGenModeRef.current = savedGenMode;
    prevSavedMediaTierRef.current = savedMediaTier;
  }, [
    open,
    user?.id,
    savedInstructions,
    savedGenMode,
    savedMediaTier,
    savedThinking,
    savedBudget,
    savedLearnHabits,
    savedWatermark,
  ]);

  // Sync genMode externally without clobbering unrelated unsaved form edits
  useEffect(() => {
    if (isSavingRef.current) return;
    const prevSaved = prevSavedGenModeRef.current;
    if (prevSaved === savedGenMode) return;
    prevSavedGenModeRef.current = savedGenMode;
    setGenMode((cur) => (cur === prevSaved ? savedGenMode : cur));
  }, [savedGenMode]);

  // Sync mediaTier externally without clobbering unrelated unsaved form edits
  useEffect(() => {
    if (isSavingRef.current) return;
    const prevSaved = prevSavedMediaTierRef.current;
    if (prevSaved === savedMediaTier) return;
    prevSavedMediaTierRef.current = savedMediaTier;
    setMediaTier((cur) => (cur === prevSaved ? savedMediaTier : cur));
  }, [savedMediaTier]);

  const isDirty = useMemo(
    () =>
      instructions !== savedInstructions ||
      genMode !== savedGenMode ||
      mediaTier !== savedMediaTier ||
      defaultThinking !== savedThinking ||
      budgetInput.trim() !== savedBudget ||
      learnHabits !== savedLearnHabits ||
      watermark !== savedWatermark,
    [
      instructions,
      savedInstructions,
      genMode,
      savedGenMode,
      mediaTier,
      savedMediaTier,
      defaultThinking,
      savedThinking,
      budgetInput,
      savedBudget,
      learnHabits,
      savedLearnHabits,
      watermark,
      savedWatermark,
    ],
  );

  useEffect(() => {
    onDirtyChange(isDirty);
    return () => onDirtyChange(false);
  }, [isDirty, onDirtyChange]);

  const save = useCallback(async () => {
    const trimmedBudget = budgetInput.trim();
    let parsedBudget: number | null = null;
    if (trimmedBudget !== '') {
      const num = Number(trimmedBudget);
      if (!Number.isFinite(num) || num <= 0) {
        throw new Error('单次任务预算上限需大于 0 元，或留空表示不限');
      }
      if (num > 100000) {
        throw new Error('单次任务预算上限不能超过 100,000 元');
      }
      parsedBudget = Math.round(num * 100) / 100;
    }

    isSavingRef.current = true;
    try {
      const curToken = token;
      if (curToken) {
        bumpGenerationModePrefSeq();
        const updated = await updateUserPreferencesApi({
          custom_instructions: instructions,
          generation_mode: genMode,
          media_tier: mediaTier,
          agent_thinking_effort: defaultThinking,
          learn_from_generations: learnHabits,
          ai_watermark: watermark,
          agent_budget_cny: parsedBudget,
        });
        if (useAuthStore.getState().token !== curToken) return;
        setSession(curToken, updated);
        setBudgetInput(parsedBudget !== null ? String(parsedBudget) : '');
        setAgentThinkingEffort(defaultThinking);
        setMediaQualityTier(mediaTier);
        setPrefGenerationMode(genMode);
      } else {
        setMediaQualityTier(mediaTier);
        setPrefGenerationMode(genMode);
      }
      if (canSyncCanvasGenMode && canvasGenMode !== genMode) {
        const ok = await updateCanvasSettings({ generation_mode: genMode });
        if (!ok) {
          throw new Error('同步当前画布生成方式失败，请重试');
        }
      }
      prevSavedGenModeRef.current = genMode;
      prevSavedMediaTierRef.current = mediaTier;
    } finally {
      isSavingRef.current = false;
    }
  }, [
    canSyncCanvasGenMode,
    canvasGenMode,
    defaultThinking,
    mediaTier,
    budgetInput,
    updateCanvasSettings,
    genMode,
    token,
    instructions,
    learnHabits,
    watermark,
    setSession,
    setAgentThinkingEffort,
    setMediaQualityTier,
    setPrefGenerationMode,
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
        label: opt.id === 'auto' ? '自适应' : opt.label,
        title: opt.desc,
      })),
    [],
  );

  const mediaTierOptions = useMemo<SegmentedOption<MediaQualityTier>[]>(
    () =>
      MEDIA_QUALITY_TIER_OPTIONS.map((opt) => ({
        value: opt.id,
        label: opt.label,
        title: opt.desc,
      })),
    [],
  );

  const agentModelOptions = useMemo<SegmentedOption<AgentModelSpec>[]>(
    () =>
      AGENT_MODEL_OPTIONS.map((opt) => ({
        value: opt.id,
        label: opt.shortLabel,
        title: `${opt.label} · ${opt.desc}`,
      })),
    [],
  );

  const selectedAgentBrainUnconfigured =
    providerStatus.loaded && !isAgentProviderConfigured(agentModel, providerStatus);

  return (
    <div className="grid grid-cols-1 gap-5 md:grid-cols-2">
      {/* Left Column: Appearance + Global Creative Instructions */}
      <div className="flex flex-col gap-5">
        {/* Card 1: 界面与外观 */}
        <div className={PANEL_CLS}>
          <div className="mb-3.5 text-[14px] font-semibold text-fg">界面与外观</div>

          <FieldBlock label="界面语言">
            <SegmentedControl
              fullWidth
              value={locale}
              onChange={setLocale}
              options={localeOptions}
            />
          </FieldBlock>

          <FieldBlock label="外观主题" className="mt-3.5">
            <SegmentedControl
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
            <span className="text-[14px] font-semibold text-fg">全局创作指令</span>
            <span className="font-mono text-[11px] text-fg-faint tabular-nums">
              {instructions.length} / 8000
            </span>
          </div>
          <Textarea
            value={instructions}
            maxLength={8000}
            rows={5}
            onChange={(e) => setInstructions(e.target.value)}
            placeholder="例如：先出分镜脚本，等我确认后再生成视频；商业视觉默认采用 4:5 画幅与克制留白…"
            className="flex-1 resize-none"
          />
          <div className="mt-3 flex items-center justify-between">
            <button
              type="button"
              onClick={() => void onNavigateSection('memory', 'user')}
              className="inline-flex items-center gap-1.5 text-[12px] font-medium text-accent hover:text-accent-hover cursor-pointer"
            >
              <Brain className="h-3.5 w-3.5" />
              <span>管理结构化个人记忆 →</span>
            </button>
          </div>
        </div>
      </div>

      {/* Right Column: Card 2: Agent 生成与思考策略 */}
      <div className={`${PANEL_CLS} flex flex-col justify-between`}>
        <div>
          <div className="mb-3.5 text-[14px] font-semibold text-fg">Agent 生成与思考策略</div>

          <FieldBlock
            label={
              <span className="inline-flex items-center gap-1.5">
                <span>Agent 主脑模型</span>
                <HelpTip label="支持在 DeepSeek（Flash / V4 Pro）与火山方舟 Doubao Seed Evolving 全模态主脑间自由切换" />
              </span>
            }
            className="mb-4"
            hint={
              selectedAgentBrainUnconfigured ? (
                <span className="inline-flex flex-wrap items-center gap-1.5 text-warn">
                  <span>
                    {isVolcengineAgentModel(agentModel)
                      ? '当前尚未配置火山方舟 API Key'
                      : '当前尚未配置 DeepSeek API Key'}
                  </span>
                  <button
                    type="button"
                    onClick={() => void onNavigateSection('providers')}
                    className="font-medium underline underline-offset-2 hover:opacity-85 cursor-pointer"
                  >
                    前往配置 →
                  </button>
                </span>
              ) : undefined
            }
          >
            <SegmentedControl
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
                <span>默认生成方式</span>
                <HelpTip label="生成前确认：付费生图/视频前先弹勾选确认卡（默认）；仅写参数：只建节点填参数由你手动触发；全自动：跳过确认连续执行到底" />
              </span>
            }
            meta={canSyncCanvasGenMode ? '同步至当前画布' : undefined}
          >
            <SegmentedControl
              fullWidth
              value={genMode}
              onChange={setGenMode}
              options={GEN_MODE_OPTIONS}
            />
          </FieldBlock>

          <FieldBlock
            label={
              <span className="inline-flex items-center gap-1.5">
                <span>默认出片档位</span>
                <HelpTip label="智能分层：分镜草稿用 Flash 省钱、角色锚点与精修上旗舰（默认）；省钱优先：默认选用 Flash 模型；画质优先：默认选用旗舰模型" />
              </span>
            }
            className="mt-4"
          >
            <SegmentedControl
              fullWidth
              value={mediaTier}
              onChange={setMediaTier}
              options={mediaTierOptions}
            />
          </FieldBlock>

          <FieldBlock
            label={
              <span className="inline-flex items-center gap-1.5">
                <span>默认思考强度</span>
                <HelpTip label="自适应：按任务复杂度自动调节推理深度（默认）；关闭：直接输出零思考延迟；低 / 高 / 最大：固定推理深度档位" />
              </span>
            }
            className="mt-4"
          >
            <SegmentedControl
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
                <span>单次任务预算上限（元）</span>
                <HelpTip label="单轮累计费用达到上限 80% 时会发出温和提醒" />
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
                placeholder="不限（0.5 ~ 100,000）"
                className="pl-7 pr-8 font-mono tabular-nums"
              />
              {budgetInput.trim() !== '' && (
                <button
                  type="button"
                  title="清空为不限"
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
                <span>沉淀创作习惯</span>
                <HelpTip label="自动将高频确认的画风与规格记入个人记忆" />
              </div>
              <Switch
                checked={learnHabits}
                onChange={setLearnHabits}
                ariaLabel="沉淀创作习惯"
              />
            </div>

            <div className="flex items-center justify-between gap-4">
              <div className="text-[13px] font-medium text-fg">附加 AI 水印</div>
              <Switch
                checked={watermark}
                onChange={setWatermark}
                ariaLabel="附加 AI 水印"
              />
            </div>
          </div>
        </div>
      </div>
    </div>
  );
}
