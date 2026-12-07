import { type FormEvent, useEffect, useRef, useState } from 'react';
import {
  ArrowRight,
  ArrowUp,
  Check,
  ChevronDown,
  Gauge,
  Globe,
  Paperclip,
  Plus,
  Sparkles,
  X,
  Zap,
} from 'lucide-react';
import { TopNavBar } from '@/components/common/TopNavBar';
import { Button, Skeleton } from '@/components/ui';
import { useEscapeLayer } from '@/hooks/useEscapeLayer';
import { fetchCanvases, updateUserPreferencesApi } from '@/lib/api';
import { continuePromptIntoCanvas } from '@/lib/continueToCanvas';
import { formatRelativeTime, getCanvasCoverGradient } from '@/lib/formatTime';
import { useI18n } from '@/lib/i18n';
import { LAYERS } from '@/lib/layers';
import { validateMediaUploadFile } from '@/lib/mediaTools';
import { useAuthStore } from '@/store/useAuthStore';
import { useCanvasStore } from '@/store/useCanvasStore';
import {
  AGENT_MODEL_OPTIONS,
  AGENT_THINKING_OPTIONS,
  MEDIA_QUALITY_TIER_OPTIONS,
  type MediaQualityTier,
  usePreferencesStore,
} from '@/store/usePreferencesStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import type { CanvasSummary } from '@/types/canvas';
import './HomeLanding.css';

const TYPE_SPEED_MS = 48;
const DELETE_SPEED_MS = 22;
const HOLD_AFTER_TYPED_MS = 2400;
const PAUSE_BETWEEN_PROMPTS_MS = 550;

let cachedHomeRecent: { userId: string; items: CanvasSummary[] } | null = null;

function getModalityDotClass(file: File): string {
  const { modality } = validateMediaUploadFile(file);
  if (modality === 'video') return 'bg-mod-video';
  if (modality === 'audio') return 'bg-mod-audio';
  return 'bg-mod-image';
}

export function HomeLanding() {
  const enterWorkspace = useCanvasStore((s) => s.enterWorkspace);
  const enterAuth = useCanvasStore((s) => s.enterAuth);
  const createAndOpenCanvas = useCanvasStore((s) => s.createAndOpenCanvas);
  const openCanvasInWorkspace = useCanvasStore((s) => s.openCanvasInWorkspace);

  const token = useAuthStore((s) => s.token);
  const user = useAuthStore((s) => s.user);
  const setAuthMode = useAuthStore((s) => s.setAuthMode);
  const setPendingIntent = useAuthStore((s) => s.setPendingIntent);
  const isAuthenticated = Boolean(token && user);
  const currentUserId = user?.id ?? null;

  const agentModel = usePreferencesStore((s) => s.agentModel);
  const setAgentModel = usePreferencesStore((s) => s.setAgentModel);
  const agentThinkingEffort = usePreferencesStore((s) => s.agentThinkingEffort);
  const setAgentThinkingEffort = usePreferencesStore((s) => s.setAgentThinkingEffort);
  const agentWebSearch = usePreferencesStore((s) => s.agentWebSearch);
  const setAgentWebSearch = usePreferencesStore((s) => s.setAgentWebSearch);
  const mediaQualityTier = usePreferencesStore((s) => s.mediaQualityTier);
  const setMediaQualityTier = usePreferencesStore((s) => s.setMediaQualityTier);
  const { locale, t } = useI18n();

  const hasWarmCache = Boolean(
    isAuthenticated && currentUserId && cachedHomeRecent?.userId === currentUserId,
  );

  const [prompt, setPrompt] = useState('');
  const [isComposing, setIsComposing] = useState(false);
  const [attachedFiles, setAttachedFiles] = useState<File[]>([]);
  const [dragOverCard, setDragOverCard] = useState(false);
  const [submitting, setSubmitting] = useState(false);

  const openSettingsModal = useRuntimeStore((s) => s.openSettingsModal);
  const setPendingByokAction = useRuntimeStore((s) => s.setPendingByokAction);

  // Recent canvases strip (strictly canvases, never folders, shown when logged in)
  const [recentCanvases, setRecentCanvases] = useState<CanvasSummary[]>(() =>
    hasWarmCache && cachedHomeRecent ? cachedHomeRecent.items : [],
  );
  const [recentReady, setRecentReady] = useState<boolean>(hasWarmCache);

  // Agent Model & Thinking Intensity dropdown states
  const [modelOpen, setModelOpen] = useState(false);
  const [thinkingOpen, setThinkingOpen] = useState(false);
  const [mediaTierOpen, setMediaTierOpen] = useState(false);

  // Typewriter state machine
  const [phraseIdx, setPhraseIdx] = useState(0);
  const [typedText, setTypedText] = useState('');
  const [phase, setPhase] = useState<'typing' | 'holding' | 'deleting' | 'pausing'>('typing');

  const promptInputRef = useRef<HTMLTextAreaElement | null>(null);
  const homeUploadInputRef = useRef<HTMLInputElement | null>(null);
  const modelRef = useRef<HTMLDivElement | null>(null);
  const thinkingRef = useRef<HTMLDivElement | null>(null);
  const mediaTierRef = useRef<HTMLDivElement | null>(null);

  // Reset composer defaults on mount while preserving user's saved default thinking effort
  useEffect(() => {
    usePreferencesStore.getState().resetAgentComposerDefaults();
    const savedEffort = useAuthStore.getState().user?.preferences?.agent_thinking_effort;
    if (
      savedEffort === 'auto' ||
      savedEffort === 'none' ||
      savedEffort === 'low' ||
      savedEffort === 'high' ||
      savedEffort === 'max'
    ) {
      usePreferencesStore.getState().setAgentThinkingEffort(savedEffort);
    }
  }, []);

  // Reset typewriter cleanly when switching language
  useEffect(() => {
    setTypedText('');
    setPhase('typing');
  }, [locale]);

  // Load user's recent 3 canvases
  useEffect(() => {
    if (!isAuthenticated || !currentUserId) {
      cachedHomeRecent = null;
      setRecentCanvases([]);
      setRecentReady(false);
      return;
    }

    const warm = cachedHomeRecent?.userId === currentUserId;
    if (warm && cachedHomeRecent) {
      setRecentCanvases(cachedHomeRecent.items);
      setRecentReady(true);
    } else {
      setRecentReady(false);
    }

    let cancelled = false;
    fetchCanvases({ limit: 3 })
      .then((list) => {
        if (cancelled) return;
        const sliced = list.slice(0, 3);
        cachedHomeRecent = { userId: currentUserId, items: sliced };
        setRecentCanvases(sliced);
        setRecentReady(true);
      })
      .catch(() => {
        if (cancelled) return;
        setRecentReady(true);
      });

    return () => {
      cancelled = true;
    };
  }, [isAuthenticated, currentUserId]);

  // Escape layer & outside-click listener for model / thinking dropdowns
  useEscapeLayer(
    modelOpen || thinkingOpen || mediaTierOpen,
    () => {
      setModelOpen(false);
      setThinkingOpen(false);
      setMediaTierOpen(false);
      return true;
    },
    LAYERS.INLINE_POPOVER,
  );

  useEffect(() => {
    if (!modelOpen && !thinkingOpen && !mediaTierOpen) return;
    const handlePointerDown = (e: PointerEvent) => {
      const tgt = e.target as Node;
      if (modelOpen && modelRef.current && !modelRef.current.contains(tgt)) {
        setModelOpen(false);
      }
      if (thinkingOpen && thinkingRef.current && !thinkingRef.current.contains(tgt)) {
        setThinkingOpen(false);
      }
      if (mediaTierOpen && mediaTierRef.current && !mediaTierRef.current.contains(tgt)) {
        setMediaTierOpen(false);
      }
    };
    window.addEventListener('pointerdown', handlePointerDown, true);
    return () => {
      window.removeEventListener('pointerdown', handlePointerDown, true);
    };
  }, [modelOpen, thinkingOpen, mediaTierOpen]);

  // Auto-resize hero textarea up to 168px
  useEffect(() => {
    const el = promptInputRef.current;
    if (!el) return;
    el.style.height = 'auto';
    const nextHeight = Math.min(168, Math.max(48, el.scrollHeight));
    el.style.height = `${nextHeight}px`;
  }, [prompt]);

  // Typewriter cycling animation
  const showTypewriter = !prompt && !isComposing && attachedFiles.length === 0;
  const rotatingPrompts = t.home.rotatingPrompts;

  useEffect(() => {
    if (!showTypewriter || rotatingPrompts.length === 0) return;

    const currentPhrase = rotatingPrompts[phraseIdx % rotatingPrompts.length];
    let timer: number;

    if (phase === 'typing') {
      if (typedText.length < currentPhrase.length) {
        timer = window.setTimeout(() => {
          setTypedText(currentPhrase.slice(0, typedText.length + 1));
        }, TYPE_SPEED_MS);
      } else {
        timer = window.setTimeout(() => {
          setPhase('holding');
        }, HOLD_AFTER_TYPED_MS);
      }
    } else if (phase === 'holding') {
      setPhase('deleting');
    } else if (phase === 'deleting') {
      if (typedText.length > 0) {
        timer = window.setTimeout(() => {
          setTypedText(currentPhrase.slice(0, typedText.length - 1));
        }, DELETE_SPEED_MS);
      } else {
        timer = window.setTimeout(() => {
          setPhase('pausing');
        }, PAUSE_BETWEEN_PROMPTS_MS);
      }
    } else if (phase === 'pausing') {
      setPhraseIdx((idx) => (idx + 1) % rotatingPrompts.length);
      setPhase('typing');
    }

    return () => window.clearTimeout(timer);
  }, [showTypewriter, rotatingPrompts, phraseIdx, typedText, phase]);

  const activeModelOption =
    AGENT_MODEL_OPTIONS.find((m) => m.id === agentModel) ?? AGENT_MODEL_OPTIONS[0];
  const activeThinkingOption =
    AGENT_THINKING_OPTIONS.find((o) => o.id === agentThinkingEffort) ?? AGENT_THINKING_OPTIONS[0];
  const activeMediaTierOption =
    MEDIA_QUALITY_TIER_OPTIONS.find((o) => o.id === mediaQualityTier) ??
    MEDIA_QUALITY_TIER_OPTIONS[0];

  const handleSelectHomeMediaTier = (tier: MediaQualityTier) => {
    setMediaQualityTier(tier);
    setMediaTierOpen(false);
    const curToken = useAuthStore.getState().token;
    if (curToken) {
      updateUserPreferencesApi({ media_tier: tier })
        .then((updated) => {
          if (useAuthStore.getState().token === curToken) {
            useAuthStore.getState().setSession(curToken, updated);
          }
        })
        .catch(() => {});
    }
  };

  const activeThinkingTriggerText =
    locale === 'en'
      ? `Think · ${activeThinkingOption.labelEn}`
      : locale === 'zh-TW'
        ? `思考 · ${
            activeThinkingOption.id === 'auto'
              ? '自動'
              : activeThinkingOption.id === 'none'
                ? '關'
                : activeThinkingOption.id === 'max'
                  ? '極高'
                  : activeThinkingOption.shortLabel
          }`
        : `思考 · ${activeThinkingOption.shortLabel}`;

  const appendValidFiles = (incoming: File[]) => {
    const valid: File[] = [];
    for (const f of incoming) {
      const check = validateMediaUploadFile(f);
      if (
        check.ok &&
        (check.modality === 'image' || check.modality === 'video' || check.modality === 'audio')
      ) {
        valid.push(f);
      } else if (check.error) {
        useRuntimeStore.getState().showToast(check.error, 'warning');
      }
    }
    if (valid.length > 0) {
      if (attachedFiles.length + valid.length > 6) {
        const limitMsg =
          locale === 'en'
            ? 'Up to 6 reference files can be attached at once'
            : locale === 'zh-TW'
              ? '最多同時附加 6 個參考素材'
              : '最多同时附加 6 个参考素材';
        useRuntimeStore.getState().showToast(limitMsg, 'warning');
      }
      setAttachedFiles((prev) => [...prev, ...valid].slice(0, 6));
    }
  };

  const executeHomeSubmit = async (bypassByok = false) => {
    if (submitting) return;
    const trimmed = prompt.trim();
    const hasPayload = Boolean(trimmed || attachedFiles.length > 0);

    if (!isAuthenticated) {
      if (hasPayload) {
        const fallbackAttachmentName =
          attachedFiles[0]?.name ??
          (locale === 'en' ? 'uploaded file' : locale === 'zh-TW' ? '上傳檔案' : '上传文件');
        const fallbackPrompt =
          locale === 'en'
            ? `Create based on reference "${fallbackAttachmentName}"`
            : locale === 'zh-TW'
              ? `基於參考素材「${fallbackAttachmentName}」進行創作`
              : `基于参考素材「${fallbackAttachmentName}」进行创作`;
        setPendingIntent({
          type: 'submit_prompt',
          prompt: trimmed || fallbackPrompt,
          attachedName: attachedFiles[0]?.name ?? null,
          uploadedFiles: attachedFiles.length > 0 ? [...attachedFiles] : undefined,
          modelId: agentModel,
          modelLabel: activeModelOption.label,
          thinkingEffort: agentThinkingEffort,
          webSearch: agentWebSearch,
        });
      } else {
        setPendingIntent({ type: 'enter_canvas' });
      }
      setAuthMode('login');
      enterAuth('login');
      return;
    }

    if (hasPayload) {
      const curProvider = useRuntimeStore.getState().providerStatus;
      if (!bypassByok && curProvider.loaded && !curProvider.deepseekEnabled) {
        const snapshotFiles = [...attachedFiles];
        const snapshotPrompt = trimmed;
        const snapshotModel = agentModel;
        const snapshotModelLabel = activeModelOption.label;
        const snapshotEffort = agentThinkingEffort;
        const snapshotWeb = agentWebSearch;
        setPendingByokAction(async () => {
          try {
            await continuePromptIntoCanvas({
              prompt: snapshotPrompt,
              uploadedFiles: snapshotFiles,
              attachedName: snapshotFiles[0]?.name ?? null,
              modelId: snapshotModel,
              modelLabel: snapshotModelLabel,
              thinkingEffort: snapshotEffort,
              webSearch: snapshotWeb,
            });
          } catch (err) {
            useRuntimeStore
              .getState()
              .showToast(
                err instanceof Error ? err.message : t.workspace.toastCreateFailed,
                'warning',
              );
          }
        });
        openSettingsModal(true, 'providers');
        return;
      }

      setSubmitting(true);
      try {
        await continuePromptIntoCanvas({
          prompt: trimmed,
          uploadedFiles: attachedFiles,
          attachedName: attachedFiles[0]?.name ?? null,
          modelId: agentModel,
          modelLabel: activeModelOption.label,
          thinkingEffort: agentThinkingEffort,
          webSearch: agentWebSearch,
        });
      } catch (err) {
        useRuntimeStore
          .getState()
          .showToast(
            err instanceof Error ? err.message : t.workspace.toastCreateFailed,
            'warning',
          );
      } finally {
        setSubmitting(false);
      }
    } else {
      setSubmitting(true);
      try {
        await createAndOpenCanvas({
          title: t.workspace.untitledCanvas,
          spaceType: 'personal',
          folderId: null,
        });
      } catch (err) {
        useRuntimeStore
          .getState()
          .showToast(
            err instanceof Error ? err.message : t.workspace.toastCreateFailed,
            'warning',
          );
      } finally {
        setSubmitting(false);
      }
    }
  };

  const handleSubmit = async (e: FormEvent) => {
    e.preventDefault();
    await executeHomeSubmit(false);
  };

  const handleNewProjectCard = async () => {
    if (submitting) return;
    setSubmitting(true);
    try {
      await createAndOpenCanvas({
        title: t.workspace.untitledCanvas,
        spaceType: 'personal',
        folderId: null,
      });
    } catch (err) {
      useRuntimeStore
        .getState()
        .showToast(
          err instanceof Error ? err.message : t.workspace.toastCreateFailed,
          'warning',
        );
    } finally {
      setSubmitting(false);
    }
  };

  const handleSelectPreset = (presetPrompt: string) => {
    setPrompt(presetPrompt);
    requestAnimationFrame(() => {
      const el = promptInputRef.current;
      if (el) {
        el.focus();
        const len = presetPrompt.length;
        el.setSelectionRange(len, len);
      }
    });
  };

  const attachedPlaceholder =
    locale === 'en'
      ? 'Add instructions, or press Enter to open canvas…'
      : locale === 'zh-TW'
        ? '補充創作要求，或直接按 Enter 進入畫布…'
        : '补充创作要求，或直接回车进入画布…';

  const attachTooltip =
    locale === 'en'
      ? 'Upload reference images, video, or audio (paste or drag & drop supported)'
      : locale === 'zh-TW'
        ? '上傳參考圖片/音視訊（支援貼上或拖放）'
        : '上传参考图片/音视频（支持粘贴或拖拽）';

  const webSearchTooltip =
    locale === 'en'
      ? 'Enable live web search & page reading'
      : locale === 'zh-TW'
        ? '開啟後支援即時聯網檢索與網頁讀取'
        : '开启后支持实时联网检索与网页读取';

  return (
    <div className="lm-home-stage flex flex-col">
      {/* Shared Top Navigation (h-14) */}
      <TopNavBar activeTab="home" />

      {/* Scrollable Main Column */}
      <div className="relative z-10 flex-1 overflow-y-auto">
        <main className="mx-auto flex w-full max-w-[780px] flex-col items-center px-4 pt-8 pb-16 sm:px-6 md:pt-12 lg:pt-[76px]">
          {/* Hero Headline & Subheadline */}
          <div className="lm-home-enter flex flex-col items-center text-center">
            <h1 className="text-[clamp(30px,3.6vw,44px)] leading-[1.15] font-semibold tracking-[-0.02em] text-fg">
              {t.home.headline}
            </h1>
            <p className="mt-3 max-w-[600px] text-[15px] leading-relaxed text-fg-muted">
              {t.home.subheadline}
            </p>
          </div>

          {/* Two-Tier Solid-Panel Composer */}
          <div className="lm-home-enter-delay-1 relative z-20 mt-9 w-full max-w-[740px]">
            <input
              ref={homeUploadInputRef}
              type="file"
              multiple
              accept="image/*,video/*,audio/*"
              className="hidden"
              onChange={(e) => {
                appendValidFiles(Array.from(e.target.files ?? []));
                e.target.value = '';
              }}
            />

            <form
              onSubmit={(e) => void handleSubmit(e)}
              onDragOver={(e) => {
                if (e.dataTransfer.types.includes('Files')) {
                  e.preventDefault();
                  setDragOverCard(true);
                }
              }}
              onDragLeave={(e) => {
                if (!e.currentTarget.contains(e.relatedTarget as Node | null)) {
                  setDragOverCard(false);
                }
              }}
              onDrop={(e) => {
                setDragOverCard(false);
                const dropped = Array.from(e.dataTransfer.files ?? []);
                if (dropped.length > 0) {
                  e.preventDefault();
                  e.stopPropagation();
                  appendValidFiles(dropped);
                }
              }}
              onClick={(e) => {
                const target = e.target as HTMLElement;
                if (!target.closest('button, input, textarea, [role="listbox"]')) {
                  promptInputRef.current?.focus();
                }
              }}
              className={`w-full rounded-[16px] border bg-panel px-[18px] pt-4 pb-3 shadow-lm-md transition-[border-color,box-shadow] duration-150 cursor-text focus-within:border-accent focus-within:ring-3 focus-within:ring-accent-ring ${
                dragOverCard ? 'border-accent ring-3 ring-accent-ring' : 'border-line-strong'
              }`}
            >
              {/* Reference Media Attachment Chips */}
              {attachedFiles.length > 0 && (
                <div className="mb-2.5 flex flex-wrap items-center gap-1.5">
                  {attachedFiles.map((file, fIdx) => (
                    <span
                      key={`${file.name}_${fIdx}`}
                      className="inline-flex h-7 max-w-[200px] items-center gap-2 rounded-[6px] border border-line bg-control pl-2.5 pr-1.5 text-[12px] font-medium text-fg"
                    >
                      <span
                        className={`h-1.5 w-1.5 shrink-0 rounded-full ${getModalityDotClass(file)}`}
                        aria-hidden="true"
                      />
                      <span className="truncate">{file.name}</span>
                      <button
                        type="button"
                        onClick={(ev) => {
                          ev.stopPropagation();
                          setAttachedFiles((prev) => prev.filter((_, i) => i !== fIdx));
                        }}
                        aria-label={`Remove ${file.name}`}
                        className="inline-flex h-4 w-4 shrink-0 items-center justify-center rounded-[4px] text-fg-muted transition-colors hover:bg-hover hover:text-fg cursor-pointer"
                      >
                        <X className="h-3 w-3" strokeWidth={1.75} />
                      </button>
                    </span>
                  ))}
                </div>
              )}

              {/* Multi-line Textarea + Typewriter Overlay */}
              <div className="relative w-full">
                {showTypewriter && (
                  <div
                    aria-hidden="true"
                    className="pointer-events-none absolute inset-0 overflow-hidden text-[15px] leading-[1.6] text-fg-faint select-none"
                  >
                    <span>{typedText}</span>
                    <span className="lm-typewriter-caret" />
                  </div>
                )}

                <textarea
                  ref={promptInputRef}
                  rows={2}
                  value={prompt}
                  onPaste={(e) => {
                    const items = Array.from(e.clipboardData?.items ?? []);
                    const pastedFiles: File[] = [];
                    for (const it of items) {
                      if (
                        it.kind === 'file' &&
                        (it.type.startsWith('image/') ||
                          it.type.startsWith('video/') ||
                          it.type.startsWith('audio/'))
                      ) {
                        const f = it.getAsFile();
                        if (f) pastedFiles.push(f);
                      }
                    }
                    if (pastedFiles.length > 0) {
                      e.preventDefault();
                      appendValidFiles(pastedFiles);
                    }
                  }}
                  onKeyDown={(e) => {
                    if (e.nativeEvent.isComposing || e.keyCode === 229) return;
                    if (e.key === 'Enter' && !e.shiftKey && !isComposing) {
                      e.preventDefault();
                      void executeHomeSubmit(false);
                    }
                  }}
                  onChange={(e) => setPrompt(e.target.value)}
                  onCompositionStart={() => setIsComposing(true)}
                  onCompositionEnd={() => setIsComposing(false)}
                  placeholder={attachedFiles.length > 0 ? attachedPlaceholder : undefined}
                  aria-label={t.home.inputAria}
                  className="relative z-10 block max-h-[168px] min-h-[48px] w-full resize-none overflow-y-auto bg-transparent p-0 text-[15px] leading-[1.6] text-fg outline-none placeholder:text-fg-faint"
                />
              </div>

              {/* Bottom Composer Toolbar */}
              <div className="mt-2.5 flex items-center gap-1.5 cursor-default">
                <button
                  type="button"
                  onClick={() => homeUploadInputRef.current?.click()}
                  title={attachTooltip}
                  className="inline-flex h-7 items-center gap-1.5 rounded-[8px] px-2 text-[12px] font-medium text-fg-muted transition-colors hover:bg-control hover:text-fg cursor-pointer"
                >
                  <Paperclip className="h-3.5 w-3.5 shrink-0" strokeWidth={1.75} aria-hidden="true" />
                  <span className="hidden sm:inline">{t.home.attachLabel}</span>
                </button>

                <div className="flex-1" />

                <div className="flex items-center gap-1.5">
                  {/* Agent Base Model Dropdown */}
                  <div ref={modelRef} className="relative">
                    <button
                      type="button"
                      aria-haspopup="listbox"
                      aria-expanded={modelOpen}
                      onClick={() => {
                        setModelOpen((v) => !v);
                        setThinkingOpen(false);
                      }}
                      className="inline-flex h-[26px] items-center gap-1 rounded-[6px] border border-line bg-control px-2.5 text-[12px] font-medium whitespace-nowrap text-fg-muted transition-colors hover:border-line-strong hover:text-fg aria-expanded:border-line-strong aria-expanded:text-fg cursor-pointer"
                    >
                      <span>{activeModelOption.label}</span>
                      <ChevronDown
                        className={`h-3.5 w-3.5 shrink-0 opacity-75 transition-transform duration-150 ${
                          modelOpen ? 'rotate-180' : ''
                        }`}
                        strokeWidth={1.75}
                        aria-hidden="true"
                      />
                    </button>

                    {modelOpen && (
                      <div
                        role="listbox"
                        aria-label={
                          locale === 'en'
                            ? 'Agent base model'
                            : locale === 'zh-TW'
                              ? 'Agent 底座模型'
                              : 'Agent 底座模型'
                        }
                        style={{ zIndex: LAYERS.INLINE_POPOVER }}
                        className="lumen-anim-popover absolute top-[calc(100%+6px)] left-0 flex max-w-[calc(100vw-32px)] min-w-[236px] flex-col gap-0.5 rounded-[8px] border border-line-strong bg-elevated p-1 shadow-lm-lg"
                      >
                        {AGENT_MODEL_OPTIONS.map((opt) => {
                          const isSelected = opt.id === agentModel;
                          const descText =
                            locale === 'en'
                              ? opt.descEn
                              : locale === 'zh-TW'
                                ? opt.id === 'deepseek:deepseek-flash'
                                  ? '高速低延遲敏捷回應'
                                  : '旗艦深度推理與複雜畫布任務拆解'
                                : opt.desc;
                          return (
                            <button
                              key={opt.id}
                              type="button"
                              role="option"
                              aria-selected={isSelected}
                              onClick={() => {
                                setAgentModel(opt.id);
                                setModelOpen(false);
                              }}
                              className={`flex w-full items-center justify-between gap-3 rounded-[6px] px-2.5 py-2 text-left transition-colors cursor-pointer ${
                                isSelected ? 'bg-control' : 'hover:bg-hover'
                              }`}
                            >
                              <span className="flex flex-col items-start gap-0.5">
                                <span
                                  className={`text-[12px] whitespace-nowrap ${
                                    isSelected ? 'font-semibold text-fg' : 'font-medium text-fg'
                                  }`}
                                >
                                  {opt.label}
                                </span>
                                <span className="text-[11px] whitespace-normal text-fg-faint sm:whitespace-nowrap">
                                  {descText}
                                </span>
                              </span>
                              {isSelected && (
                                <Check
                                  className="h-3.5 w-3.5 shrink-0 text-accent"
                                  strokeWidth={1.75}
                                  aria-hidden="true"
                                />
                              )}
                            </button>
                          );
                        })}
                      </div>
                    )}
                  </div>

                  {/* Thinking Intensity Dropdown */}
                  <div ref={thinkingRef} className="relative">
                    <button
                      type="button"
                      aria-haspopup="listbox"
                      aria-expanded={thinkingOpen}
                      onClick={() => {
                        setThinkingOpen((v) => !v);
                        setModelOpen(false);
                        setMediaTierOpen(false);
                      }}
                      className="inline-flex h-[26px] items-center gap-1.5 rounded-[6px] border border-line bg-control px-2.5 text-[12px] font-medium whitespace-nowrap text-fg-muted transition-colors hover:border-line-strong hover:text-fg aria-expanded:border-line-strong aria-expanded:text-fg cursor-pointer"
                    >
                      {activeThinkingOption.id === 'auto' ? (
                        <Sparkles className="h-3.5 w-3.5 shrink-0" strokeWidth={1.75} aria-hidden="true" />
                      ) : (
                        <Gauge className="h-3.5 w-3.5 shrink-0" strokeWidth={1.75} aria-hidden="true" />
                      )}
                      <span className="hidden sm:inline">{activeThinkingTriggerText}</span>
                    </button>

                    {thinkingOpen && (
                      <div
                        role="listbox"
                        aria-label={
                          locale === 'en'
                            ? 'Thinking intensity'
                            : locale === 'zh-TW'
                              ? '思考強度'
                              : '思考强度'
                        }
                        style={{ zIndex: LAYERS.INLINE_POPOVER }}
                        className="lumen-anim-popover absolute top-[calc(100%+6px)] right-0 flex max-w-[calc(100vw-32px)] min-w-[184px] flex-col gap-0.5 rounded-[8px] border border-line-strong bg-elevated p-1 shadow-lm-lg sm:right-auto sm:left-0"
                      >
                        {AGENT_THINKING_OPTIONS.map((opt) => {
                          const isSelected = opt.id === agentThinkingEffort;
                          const label =
                            locale === 'en'
                              ? opt.labelEn
                              : locale === 'zh-TW'
                                ? opt.id === 'auto'
                                  ? '智能自適應'
                                  : opt.id === 'none'
                                    ? '關閉'
                                    : opt.label
                                : opt.label;
                          return (
                            <button
                              key={opt.id}
                              type="button"
                              role="option"
                              aria-selected={isSelected}
                              onClick={() => {
                                setAgentThinkingEffort(opt.id);
                                setThinkingOpen(false);
                              }}
                              className={`flex w-full items-center justify-between gap-3 rounded-[6px] px-2.5 py-1.5 text-left transition-colors cursor-pointer ${
                                isSelected ? 'bg-control' : 'hover:bg-hover'
                              }`}
                            >
                              <span className="inline-flex items-center gap-2">
                                {opt.id === 'auto' ? (
                                  <Sparkles
                                    className="h-3.5 w-3.5 shrink-0 text-fg-muted"
                                    strokeWidth={1.75}
                                    aria-hidden="true"
                                  />
                                ) : (
                                  <Gauge
                                    className="h-3.5 w-3.5 shrink-0 text-fg-muted"
                                    strokeWidth={1.75}
                                    aria-hidden="true"
                                  />
                                )}
                                <span
                                  className={`text-[12px] whitespace-nowrap ${
                                    isSelected ? 'font-semibold text-fg' : 'font-medium text-fg'
                                  }`}
                                >
                                  {label}
                                </span>
                              </span>
                              {isSelected && (
                                <Check
                                  className="h-3.5 w-3.5 shrink-0 text-accent"
                                  strokeWidth={1.75}
                                  aria-hidden="true"
                                />
                              )}
                            </button>
                          );
                        })}
                      </div>
                    )}
                  </div>

                    {/* Media Generation Quality Tier Dropdown */}
                  <div ref={mediaTierRef} className="relative">
                    <button
                      type="button"
                      aria-haspopup="listbox"
                      aria-expanded={mediaTierOpen}
                      onClick={() => {
                        setMediaTierOpen((v) => !v);
                        setModelOpen(false);
                        setThinkingOpen(false);
                      }}
                      title={
                        locale === 'en'
                          ? `${activeMediaTierOption.labelEn}: ${activeMediaTierOption.descEn}`
                          : `出片档位：${activeMediaTierOption.label}（${activeMediaTierOption.desc}）`
                      }
                      className={`inline-flex h-[26px] items-center gap-1.5 rounded-[6px] border px-2.5 text-[12px] font-medium whitespace-nowrap transition-colors cursor-pointer ${
                        activeMediaTierOption.id === 'economy'
                          ? 'border-ok/35 bg-ok/10 text-ok hover:bg-ok/16'
                          : 'border-line bg-control text-fg-muted hover:border-line-strong hover:text-fg aria-expanded:border-line-strong aria-expanded:text-fg'
                      }`}
                    >
                      {activeMediaTierOption.id === 'economy' ? (
                        <Zap className="h-3.5 w-3.5 shrink-0" strokeWidth={1.75} aria-hidden="true" />
                      ) : (
                        <Sparkles
                          className="h-3.5 w-3.5 shrink-0"
                          strokeWidth={1.75}
                          aria-hidden="true"
                        />
                      )}
                      <span className="hidden sm:inline">
                        {locale === 'en'
                          ? `Media · ${activeMediaTierOption.shortLabelEn}`
                          : `出片 · ${activeMediaTierOption.shortLabel}`}
                      </span>
                    </button>

                    {mediaTierOpen && (
                      <div
                        role="listbox"
                        aria-label={locale === 'en' ? 'Media quality tier' : '出片档位'}
                        style={{ zIndex: LAYERS.INLINE_POPOVER }}
                        className="lumen-anim-popover absolute top-[calc(100%+6px)] right-0 flex max-w-[calc(100vw-32px)] min-w-[236px] flex-col gap-0.5 rounded-[8px] border border-line-strong bg-elevated p-1 shadow-lm-lg sm:right-auto sm:left-0"
                      >
                        {MEDIA_QUALITY_TIER_OPTIONS.map((opt) => {
                          const isSelected = opt.id === mediaQualityTier;
                          return (
                            <button
                              key={opt.id}
                              type="button"
                              role="option"
                              aria-selected={isSelected}
                              onClick={() => handleSelectHomeMediaTier(opt.id)}
                              className={`flex w-full items-center justify-between gap-3 rounded-[6px] px-2.5 py-2 text-left transition-colors cursor-pointer ${
                                isSelected ? 'bg-control' : 'hover:bg-hover'
                              }`}
                            >
                              <span className="flex flex-col items-start gap-0.5">
                                <span
                                  className={`inline-flex items-center gap-1.5 text-[12px] whitespace-nowrap ${
                                    isSelected ? 'font-semibold text-fg' : 'font-medium text-fg'
                                  }`}
                                >
                                  {opt.id === 'economy' ? (
                                    <Zap className="h-3.5 w-3.5 shrink-0 text-ok" strokeWidth={1.75} />
                                  ) : (
                                    <Sparkles
                                      className="h-3.5 w-3.5 shrink-0 text-fg-muted"
                                      strokeWidth={1.75}
                                    />
                                  )}
                                  <span>{locale === 'en' ? opt.labelEn : opt.label}</span>
                                </span>
                                <span className="text-[11px] leading-snug text-fg-faint">
                                  {locale === 'en' ? opt.descEn : opt.desc}
                                </span>
                              </span>
                              {isSelected && (
                                <Check
                                  className="h-3.5 w-3.5 shrink-0 text-accent"
                                  strokeWidth={1.75}
                                  aria-hidden="true"
                                />
                              )}
                            </button>
                          );
                        })}
                      </div>
                    )}
                  </div>

                  {/* Web Search Toggle Chip */}
                  <button
                    type="button"
                    aria-pressed={agentWebSearch}
                    onClick={() => setAgentWebSearch(!agentWebSearch)}
                    title={webSearchTooltip}
                    className={`inline-flex h-[26px] items-center gap-1.5 rounded-[6px] border px-2.5 text-[12px] font-medium whitespace-nowrap transition-colors cursor-pointer ${
                      agentWebSearch
                        ? 'border-accent/40 bg-accent-soft text-accent'
                        : 'border-line bg-control text-fg-muted hover:border-line-strong hover:text-fg'
                    }`}
                  >
                    <Globe className="h-3.5 w-3.5 shrink-0" strokeWidth={1.75} aria-hidden="true" />
                    <span className="hidden sm:inline">{t.home.smartSearch}</span>
                  </button>

                  {/* Primary Submit Button (32x32 rounded-[8px]) */}
                  <button
                    type="submit"
                    disabled={submitting}
                    aria-label={t.home.sendAria}
                    className="lm-press ml-1 inline-flex h-8 w-8 shrink-0 items-center justify-center rounded-[8px] bg-accent text-accent-fg shadow-lm-sm transition-colors hover:bg-accent-hover disabled:pointer-events-none disabled:opacity-45 cursor-pointer"
                  >
                    <ArrowUp className="h-4 w-4" strokeWidth={1.75} aria-hidden="true" />
                  </button>
                </div>
              </div>
            </form>

            {/* 4 Text-Only Scene Preset Chips */}
            <div className="mt-3.5 flex flex-wrap items-center justify-center gap-2">
              {t.home.presets.map((preset) => (
                <button
                  key={preset.id}
                  type="button"
                  onClick={() => handleSelectPreset(preset.prompt)}
                  className="inline-flex h-[26px] items-center rounded-[6px] border border-line bg-transparent px-2.5 text-[12px] font-medium whitespace-nowrap text-fg-muted transition-colors hover:border-line-strong hover:bg-control/60 hover:text-fg cursor-pointer"
                >
                  {preset.label}
                </button>
              ))}
            </div>
          </div>

          {/* Logged-In Recent Canvases Section */}
          {isAuthenticated && (
            <section
              aria-label={t.home.recentAria}
              className="lm-home-enter-delay-2 relative z-10 mt-10 w-full max-w-[740px] md:mt-12"
            >
              {/* Section Header */}
              <div className="mb-3 flex items-center justify-between gap-2">
                <h2 className="text-[13px] font-semibold text-fg">{t.home.recentTitle}</h2>

                <div className="flex items-center gap-1">
                  <Button
                    variant="ghost"
                    size="sm"
                    disabled={submitting}
                    icon={<Plus className="h-3.5 w-3.5" strokeWidth={1.75} />}
                    onClick={() => void handleNewProjectCard()}
                  >
                    {t.home.newProject}
                  </Button>

                  <Button
                    variant="ghost"
                    size="sm"
                    onClick={() => enterWorkspace()}
                  >
                    <span>{t.home.allProjects}</span>
                    <ArrowRight className="h-3.5 w-3.5" strokeWidth={1.75} aria-hidden="true" />
                  </Button>
                </div>
              </div>

              {/* 3-Column 16:10 Cover Cards / Skeletons / Empty State */}
              {!recentReady ? (
                <div className="grid grid-cols-1 gap-4 sm:grid-cols-3">
                  {[0, 1, 2].map((idx) => (
                    <div key={idx} className="flex flex-col">
                      <Skeleton className="aspect-[16/10] w-full rounded-[10px]" />
                      <Skeleton className="mt-2.5 h-3.5 w-2/3 rounded-[4px]" />
                      <Skeleton className="mt-1.5 h-3 w-1/3 rounded-[4px]" />
                    </div>
                  ))}
                </div>
              ) : recentCanvases.length === 0 ? (
                <button
                  type="button"
                  disabled={submitting}
                  onClick={() => void handleNewProjectCard()}
                  className="lm-home-recent-in group flex w-full flex-col items-center justify-center rounded-[12px] border border-dashed border-line-strong bg-panel/50 px-6 py-9 text-center transition-colors hover:border-fg-faint hover:bg-panel disabled:pointer-events-none disabled:opacity-50 cursor-pointer"
                >
                  <span className="mb-2.5 inline-flex h-9 w-9 items-center justify-center rounded-[8px] border border-line bg-control text-fg-muted transition-colors group-hover:text-fg">
                    <Plus className="h-4 w-4" strokeWidth={1.75} aria-hidden="true" />
                  </span>
                  <span className="text-[13px] font-medium text-fg">{t.home.newProject}</span>
                  <span className="mt-1 text-[12px] text-fg-faint">{t.workspace.emptyDesc}</span>
                </button>
              ) : (
                <div className="lm-home-recent-in grid grid-cols-1 gap-4 sm:grid-cols-3">
                  {recentCanvases.slice(0, 3).map((cvs) => (
                    <button
                      key={cvs.id}
                      type="button"
                      onClick={() =>
                        void openCanvasInWorkspace(cvs.id).catch((err) => {
                          useRuntimeStore
                            .getState()
                            .showToast(
                              err instanceof Error ? err.message : t.workspace.toastLoadFailed,
                              'warning',
                            );
                        })
                      }
                      className="group flex min-w-0 flex-col text-left cursor-pointer"
                    >
                      <div className="w-full overflow-hidden rounded-[10px] border border-line bg-panel transition-colors duration-150 group-hover:border-line-strong">
                        <div
                          style={
                            cvs.cover_url
                              ? {
                                  backgroundImage: `url(${cvs.cover_url})`,
                                  backgroundSize: 'cover',
                                  backgroundPosition: 'center',
                                }
                              : { background: getCanvasCoverGradient(cvs.id) }
                          }
                          className="aspect-[16/10] w-full transition-transform duration-300 ease-out group-hover:scale-[1.025]"
                        />
                      </div>
                      <div className="mt-2 truncate text-[13px] font-medium text-fg">
                        {cvs.title || t.workspace.untitledCanvas}
                      </div>
                      <div className="mt-0.5 truncate text-[12px] text-fg-faint tabular-nums">
                        {t.home.editedPrefix} {formatRelativeTime(cvs.updated_at, locale)}
                      </div>
                    </button>
                  ))}
                </div>
              )}
            </section>
          )}
        </main>
      </div>
    </div>
  );
}
