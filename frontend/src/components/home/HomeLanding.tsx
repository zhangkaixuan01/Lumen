import {
  type FormEvent,
  lazy,
  Suspense,
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from 'react';
import {
  ArrowRight,
  ArrowUp,
  Check,
  ChevronDown,
  FastForward,
  Gauge,
  Gem,
  Globe,
  Hand,
  Layers,
  Loader2,
  Music,
  Paperclip,
  Play,
  Plus,
  ShieldCheck,
  Sparkles,
  X,
  Zap,
  ZoomIn,
} from 'lucide-react';
import type { MediaLightboxItem } from '@/components/common/MediaLightboxModal';
import { McpPlusMenuSection } from '@/components/common/McpPlusMenuSection';
import { TopNavBar } from '@/components/common/TopNavBar';
import { HomeAuroraCanvas } from '@/components/home/HomeAuroraCanvas';
import { Button, Skeleton } from '@/components/ui';
import {
  isAgentProviderConfigured,
  isVolcengineAgentModel,
} from '@/config/agentPreferences';
import { useEscapeLayer } from '@/hooks/useEscapeLayer';
import { fetchCanvases, updateUserPreferencesApi } from '@/lib/api';
import { formatRelativeTime, getCanvasCoverGradient } from '@/lib/formatTime';
import {
  resolveEffectiveGenerationMode,
  switchGenerationMode,
} from '@/lib/generationModeSync';
import { useI18n } from '@/lib/i18n';
import { LAYERS } from '@/lib/layers';
import { validateMediaUploadFile } from '@/lib/mediaTools';
import { preloadCanvasStudioChunks, scheduleIdleStudioPreload } from '@/lib/preloadStudio';
import { useAuthStore } from '@/store/useAuthStore';
import { useNavigationStore } from '@/store/useNavigationStore';
import {
  AGENT_MODEL_OPTIONS,
  AGENT_THINKING_OPTIONS,
  GENERATION_MODE_OPTIONS,
  type GenerationModeSpec,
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

const MediaLightboxModal = lazy(() => import('@/components/common/MediaLightboxModal'));

let cachedHomeRecent: { userId: string; items: CanvasSummary[] } | null = null;

interface HomeAttachmentItem {
  id: string;
  file: File;
  objectUrl: string;
  modality: 'image' | 'video' | 'audio';
}

function formatFileSizeShort(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes <= 0) return '';
  if (bytes < 1024 * 1024) return `${Math.max(1, Math.round(bytes / 1024))} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

export function HomeLanding() {
  const enterWorkspace = useNavigationStore((s) => s.enterWorkspace);
  const enterAuth = useNavigationStore((s) => s.enterAuth);
  const createAndOpenCanvas = useNavigationStore((s) => s.createAndOpenCanvas);
  const openCanvasInWorkspace = useNavigationStore((s) => s.openCanvasInWorkspace);
  const openingCanvasId = useNavigationStore((s) => s.openingCanvasId);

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
  const prefGenerationMode = usePreferencesStore((s) => s.generationMode);
  const generationMode = resolveEffectiveGenerationMode(undefined, undefined, prefGenerationMode);
  const { locale, t } = useI18n();

  const hasWarmCache = Boolean(
    isAuthenticated && currentUserId && cachedHomeRecent?.userId === currentUserId,
  );

  const [prompt, setPrompt] = useState('');
  const [isComposing, setIsComposing] = useState(false);
  const [attachedItems, setAttachedItems] = useState<HomeAttachmentItem[]>([]);
  const [videoDurations, setVideoDurations] = useState<Record<string, number>>({});
  const [previewIdx, setPreviewIdx] = useState<number | null>(null);
  const [everPreviewed, setEverPreviewed] = useState(false);
  const [dragOverCard, setDragOverCard] = useState(false);
  const [submitting, setSubmitting] = useState(false);

  const attachedItemsRef = useRef<HomeAttachmentItem[]>(attachedItems);
  attachedItemsRef.current = attachedItems;
  const liveObjectUrlsRef = useRef<Set<string>>(new Set());
  const attachedFiles = useMemo(() => attachedItems.map((it) => it.file), [attachedItems]);
  const lightboxItems = useMemo<MediaLightboxItem[]>(
    () =>
      attachedItems.map((it) => ({
        id: it.id,
        url: it.objectUrl,
        modality: it.modality,
        title: it.file.name,
        metaText: formatFileSizeShort(it.file.size),
        mimeType: it.file.type,
      })),
    [attachedItems],
  );

  useEffect(() => {
    const urlSet = liveObjectUrlsRef.current;
    return () => {
      for (const u of urlSet) {
        URL.revokeObjectURL(u);
      }
      urlSet.clear();
    };
  }, []);

  const openSettingsModal = useRuntimeStore((s) => s.openSettingsModal);
  const setPendingByokAction = useRuntimeStore((s) => s.setPendingByokAction);
  const providerStatus = useRuntimeStore((s) => s.providerStatus);

  // Recent canvases strip (strictly canvases, never folders, shown when logged in)
  const [recentCanvases, setRecentCanvases] = useState<CanvasSummary[]>(() =>
    hasWarmCache && cachedHomeRecent ? cachedHomeRecent.items : [],
  );
  const [recentReady, setRecentReady] = useState<boolean>(hasWarmCache);

  // Agent Model, Thinking Intensity, Media Tier, Generation Confirmation & Plus dropdown states
  const [plusOpen, setPlusOpen] = useState(false);
  const [modelOpen, setModelOpen] = useState(false);
  const [thinkingOpen, setThinkingOpen] = useState(false);
  const [mediaTierOpen, setMediaTierOpen] = useState(false);
  const [genModeOpen, setGenModeOpen] = useState(false);

  // Typewriter state machine
  const [phraseIdx, setPhraseIdx] = useState(0);
  const [typedText, setTypedText] = useState('');
  const [phase, setPhase] = useState<'typing' | 'holding' | 'deleting' | 'pausing'>('typing');

  const promptInputRef = useRef<HTMLTextAreaElement | null>(null);
  const homeUploadInputRef = useRef<HTMLInputElement | null>(null);
  const plusRef = useRef<HTMLDivElement | null>(null);
  const modelRef = useRef<HTMLDivElement | null>(null);
  const thinkingRef = useRef<HTMLDivElement | null>(null);
  const mediaTierRef = useRef<HTMLDivElement | null>(null);
  const genModeRef = useRef<HTMLDivElement | null>(null);

  // Reset composer defaults on mount while preserving user's saved default thinking effort
  useEffect(() => {
    if (useRuntimeStore.getState().pendingByokAction) return;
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

  // Warm CanvasWorkspaceShell + InfiniteCanvas chunks during idle time once logged in
  useEffect(() => {
    if (!isAuthenticated) return;
    return scheduleIdleStudioPreload();
  }, [isAuthenticated]);

  useEffect(() => {
    if (previewIdx === null) return;
    setEverPreviewed(true);
    if (attachedItems.length === 0) {
      setPreviewIdx(null);
      return;
    }
    if (previewIdx >= attachedItems.length) {
      setPreviewIdx(attachedItems.length - 1);
    }
  }, [attachedItems.length, previewIdx]);

  // Escape layer & outside-click listener for model / thinking / tier / generation-mode dropdowns
  useEscapeLayer(
    plusOpen || modelOpen || thinkingOpen || mediaTierOpen || genModeOpen,
    () => {
      setPlusOpen(false);
      setModelOpen(false);
      setThinkingOpen(false);
      setMediaTierOpen(false);
      setGenModeOpen(false);
      return true;
    },
    LAYERS.INLINE_POPOVER,
  );

  useEffect(() => {
    if (!plusOpen && !modelOpen && !thinkingOpen && !mediaTierOpen && !genModeOpen) return;
    const handlePointerDown = (e: PointerEvent) => {
      const tgt = e.target as Node;
      if (plusOpen && plusRef.current && !plusRef.current.contains(tgt)) {
        setPlusOpen(false);
      }
      if (modelOpen && modelRef.current && !modelRef.current.contains(tgt)) {
        setModelOpen(false);
      }
      if (thinkingOpen && thinkingRef.current && !thinkingRef.current.contains(tgt)) {
        setThinkingOpen(false);
      }
      if (mediaTierOpen && mediaTierRef.current && !mediaTierRef.current.contains(tgt)) {
        setMediaTierOpen(false);
      }
      if (genModeOpen && genModeRef.current && !genModeRef.current.contains(tgt)) {
        setGenModeOpen(false);
      }
    };
    window.addEventListener('pointerdown', handlePointerDown, true);
    return () => {
      window.removeEventListener('pointerdown', handlePointerDown, true);
    };
  }, [plusOpen, modelOpen, thinkingOpen, mediaTierOpen, genModeOpen]);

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
  const activeGenModeOption =
    GENERATION_MODE_OPTIONS.find((o) => o.id === generationMode) ?? GENERATION_MODE_OPTIONS[0];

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

  const handleSelectHomeGenMode = (mode: GenerationModeSpec) => {
    setGenModeOpen(false);
    if (mode === generationMode) return;
    void switchGenerationMode(mode);
  };

  const renderGenModeIcon = (mode: GenerationModeSpec, colorize = false) => {
    if (mode === 'manual') {
      return (
        <Hand
          className={`h-3.5 w-3.5 shrink-0 ${colorize ? 'text-fg-muted' : ''}`}
          strokeWidth={1.75}
          aria-hidden="true"
        />
      );
    }
    if (mode === 'auto') {
      return (
        <FastForward
          className={`h-3.5 w-3.5 shrink-0 ${colorize ? 'text-warn' : ''}`}
          strokeWidth={1.75}
          aria-hidden="true"
        />
      );
    }
    return (
      <ShieldCheck
        className={`h-3.5 w-3.5 shrink-0 ${colorize ? 'text-accent' : ''}`}
        strokeWidth={1.75}
        aria-hidden="true"
      />
    );
  };

  const activeGenModeShortText =
    locale === 'en'
      ? activeGenModeOption.shortLabelEn
      : locale === 'zh-TW'
        ? activeGenModeOption.shortLabelTw
        : activeGenModeOption.shortLabel;

  const activeThinkingTriggerText =
    locale === 'en'
      ? `Think · ${activeThinkingOption.labelEn}`
      : locale === 'zh-TW'
        ? `思考 · ${activeThinkingOption.shortLabelTw}`
        : `思考 · ${activeThinkingOption.shortLabel}`;

  const removeAttachmentById = useCallback((targetId: string) => {
    const prev = attachedItemsRef.current;
    const hit = prev.find((it) => it.id === targetId);
    if (!hit) return;
    URL.revokeObjectURL(hit.objectUrl);
    liveObjectUrlsRef.current.delete(hit.objectUrl);
    const next = prev.filter((it) => it.id !== targetId);
    attachedItemsRef.current = next;
    setAttachedItems(next);
    setVideoDurations((prevDur) => {
      if (!(targetId in prevDur)) return prevDur;
      const nextDur = { ...prevDur };
      delete nextDur[targetId];
      return nextDur;
    });
  }, []);

  const hasHomeClearable = prompt.length > 0 || attachedItems.length > 0;
  const handleClearHomeComposer = useCallback(() => {
    setPrompt('');
    const prev = attachedItemsRef.current;
    if (prev.length > 0) {
      for (const it of prev) {
        URL.revokeObjectURL(it.objectUrl);
        liveObjectUrlsRef.current.delete(it.objectUrl);
      }
      attachedItemsRef.current = [];
      setAttachedItems([]);
    }
    setVideoDurations({});
    requestAnimationFrame(() => {
      promptInputRef.current?.focus();
    });
  }, []);

  const appendValidFiles = (incoming: File[]) => {
    const valid: { file: File; modality: 'image' | 'video' | 'audio' }[] = [];
    for (const f of incoming) {
      const check = validateMediaUploadFile(f);
      if (
        check.ok &&
        (check.modality === 'image' || check.modality === 'video' || check.modality === 'audio')
      ) {
        valid.push({ file: f, modality: check.modality });
      } else if (check.error) {
        useRuntimeStore.getState().showToast(check.error, 'warning');
      }
    }
    if (valid.length > 0) {
      const prev = attachedItemsRef.current;
      if (prev.length + valid.length > 6) {
        const limitMsg =
          locale === 'en'
            ? 'Up to 6 reference files can be attached at once'
            : locale === 'zh-TW'
              ? '最多同時附加 6 個參考素材'
              : '最多同时附加 6 个参考素材';
        useRuntimeStore.getState().showToast(limitMsg, 'warning');
      }
      const room = Math.max(0, 6 - prev.length);
      if (room > 0) {
        const created: HomeAttachmentItem[] = valid.slice(0, room).map(({ file, modality }) => {
          const objectUrl = URL.createObjectURL(file);
          liveObjectUrlsRef.current.add(objectUrl);
          return {
            id: `att_${Date.now()}_${Math.random().toString(36).slice(2, 8)}`,
            file,
            objectUrl,
            modality,
          };
        });
        const next = [...prev, ...created];
        attachedItemsRef.current = next;
        setAttachedItems(next);
      }
    }
  };

  const executeHomeSubmitRef = useRef<(bypassByok?: boolean) => Promise<void>>(async () => {});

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
          generationMode,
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
      if (
        !bypassByok &&
        curProvider.loaded &&
        !isAgentProviderConfigured(agentModel, curProvider)
      ) {
        setPendingByokAction(() => executeHomeSubmitRef.current(true));
        const missingMsg = isVolcengineAgentModel(agentModel)
          ? locale === 'en'
            ? 'Please configure your Volcengine Ark API Key in Settings first'
            : locale === 'zh-TW'
              ? '請先在設定中配置火山方舟 API Key'
              : '请先在设置中配置火山方舟 API Key'
          : locale === 'en'
            ? 'Please configure your DeepSeek API Key in Settings first'
            : locale === 'zh-TW'
              ? '請先在設定中配置 DeepSeek API Key'
              : '请先在设置中配置 DeepSeek API Key';
        useRuntimeStore.getState().showToast(missingMsg, 'info');
        openSettingsModal(true, 'providers');
        return;
      }

      setSubmitting(true);
      try {
        const { continuePromptIntoCanvas } = await import('@/lib/continueToCanvas');
        await continuePromptIntoCanvas({
          prompt: trimmed,
          uploadedFiles: attachedFiles,
          attachedName: attachedFiles[0]?.name ?? null,
          modelId: agentModel,
          modelLabel: activeModelOption.label,
          thinkingEffort: agentThinkingEffort,
          webSearch: agentWebSearch,
          generationMode,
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
  executeHomeSubmitRef.current = executeHomeSubmit;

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
      {/* Full-Viewport Swirling Silk-Smoke Aurora Stage */}
      <HomeAuroraCanvas />

      {/* Shared Top Navigation (h-14) */}
      <TopNavBar activeTab="home" />

      {/* Scrollable Main Column — distinct vertical balance for guest vs logged-in (with recent canvases) */}
      <div className="relative z-10 flex flex-1 flex-col overflow-y-auto">
        <div
          aria-hidden="true"
          style={{ flexGrow: isAuthenticated ? 0.78 : 0.52 }}
          className={
            isAuthenticated
              ? 'min-h-[52px] sm:min-h-[76px] shrink-0'
              : 'min-h-[36px] sm:min-h-[48px] shrink-0'
          }
        />
        <main className="mx-auto flex w-full max-w-[780px] shrink-0 flex-col items-center px-4 pt-8 pb-10 sm:px-6">
          {/* Hero Headline */}
          <div className="lm-home-enter flex flex-col items-center text-center">
            <h1 className="text-[clamp(32px,3.8vw,46px)] leading-[1.14] font-semibold tracking-[-0.03em] text-fg">
              {t.home.headline}
            </h1>
          </div>

          {/* Two-Tier Solid-Panel Composer */}
          <div className="lm-home-enter-delay-1 relative z-30 mt-7 w-full max-w-[740px]">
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
              className={`relative z-30 w-full rounded-[24px] border bg-white/74 dark:bg-[#12151f]/76 px-5 pt-4.5 pb-3.5 shadow-[0_20px_56px_-14px_rgba(15,18,28,0.1),0_2px_10px_rgba(15,18,28,0.04),inset_0_1px_0_rgba(255,255,255,0.92)] dark:shadow-lm-lg backdrop-blur-2xl transition-[border-color,box-shadow,background-color] duration-200 cursor-text focus-within:border-accent/45 focus-within:bg-white/88 dark:focus-within:bg-[#151824]/88 focus-within:ring-4 focus-within:ring-accent-ring ${
                dragOverCard
                  ? 'border-accent ring-4 ring-accent-ring'
                  : 'border-line-strong/80 dark:border-white/12'
              }`}
            >
              {hasHomeClearable && (
                <button
                  type="button"
                  disabled={submitting}
                  onClick={(e) => {
                    e.stopPropagation();
                    handleClearHomeComposer();
                  }}
                  title={
                    locale === 'en'
                      ? 'Clear input'
                      : locale === 'zh-TW'
                        ? '清空輸入'
                        : '清空输入'
                  }
                  aria-label={
                    locale === 'en'
                      ? 'Clear input'
                      : locale === 'zh-TW'
                        ? '清空輸入'
                        : '清空输入'
                  }
                  className="absolute top-3 right-3 z-20 inline-flex h-6 w-6 items-center justify-center rounded-full text-fg-faint transition-colors hover:bg-control/85 hover:text-fg disabled:pointer-events-none disabled:opacity-45 cursor-pointer"
                >
                  <X className="h-3.5 w-3.5" strokeWidth={2} aria-hidden="true" />
                </button>
              )}

              {/* Reference Media Visual Thumbnails (Click to Enlarge) */}
              {attachedItems.length > 0 && (
                <div
                  onClick={(e) => e.stopPropagation()}
                  className={`mb-3 flex flex-wrap items-center gap-2.5 cursor-default ${
                    hasHomeClearable ? 'pr-7' : ''
                  }`}
                >
                  {attachedItems.map((item, fIdx) => (
                    <div key={item.id} className="group/att relative shrink-0">
                      {item.modality === 'audio' ? (
                        <button
                          type="button"
                          title={item.file.name}
                          onClick={() => setPreviewIdx(fIdx)}
                          className="flex h-14 max-w-[176px] items-center gap-2.5 rounded-[12px] border border-line bg-panel/90 px-3 text-left shadow-2xs transition-all duration-150 hover:border-line-strong hover:shadow-lm-sm cursor-zoom-in"
                        >
                          <span className="flex h-8 w-8 shrink-0 items-center justify-center rounded-[9px] bg-accent-soft text-accent">
                            <Music className="h-4 w-4" strokeWidth={1.8} />
                          </span>
                          <span className="min-w-0 flex-1">
                            <span className="block truncate text-[12px] font-medium text-fg">
                              {item.file.name}
                            </span>
                            <span className="block text-[10px] text-fg-faint tabular-nums">
                              {formatFileSizeShort(item.file.size) || 'Audio'}
                            </span>
                          </span>
                        </button>
                      ) : (
                        <button
                          type="button"
                          title={item.file.name}
                          onClick={() => setPreviewIdx(fIdx)}
                          className="relative block h-14 w-14 overflow-hidden rounded-[12px] border border-line bg-control shadow-2xs transition-all duration-150 hover:border-line-strong hover:shadow-lm-sm cursor-zoom-in"
                        >
                          {item.modality === 'video' ? (
                            <>
                              <video
                                src={item.objectUrl}
                                muted
                                playsInline
                                preload="metadata"
                                onLoadedMetadata={(e) => {
                                  const v = e.currentTarget;
                                  const dur =
                                    Number.isFinite(v.duration) && v.duration > 0
                                      ? v.duration
                                      : 0;
                                  if (dur > 0) {
                                    setVideoDurations((prev) =>
                                      prev[item.id] === dur ? prev : { ...prev, [item.id]: dur },
                                    );
                                  }
                                  const targetTime = Math.min(0.1, (dur || 1) / 2);
                                  if (v.dataset.thumbSeeked !== '1' && v.currentTime < targetTime) {
                                    try {
                                      v.currentTime = targetTime;
                                      v.dataset.thumbSeeked = '1';
                                    } catch {
                                      // Ignore seek errors on unready media
                                    }
                                  }
                                }}
                                onLoadedData={(e) => {
                                  const v = e.currentTarget;
                                  const dur =
                                    Number.isFinite(v.duration) && v.duration > 0
                                      ? v.duration
                                      : 0;
                                  const targetTime = Math.min(0.1, (dur || 1) / 2);
                                  if (v.dataset.thumbSeeked !== '1' && v.currentTime < targetTime) {
                                    try {
                                      v.currentTime = targetTime;
                                      v.dataset.thumbSeeked = '1';
                                    } catch {
                                      // Ignore seek errors on unready media
                                    }
                                  }
                                }}
                                className="h-full w-full object-cover transition-transform duration-200 group-hover/att:scale-105"
                              />
                              <span className="pointer-events-none absolute right-1 bottom-1 left-1 flex items-center justify-between gap-1">
                                <span className="inline-flex h-4 w-4 shrink-0 items-center justify-center rounded-full bg-black/65 text-white backdrop-blur-[2px]">
                                  <Play className="h-2.5 w-2.5 fill-current" />
                                </span>
                                {videoDurations[item.id] && videoDurations[item.id] > 0 && (() => {
                                  const clampedSec = Math.max(
                                    1,
                                    Math.round(videoDurations[item.id]),
                                  );
                                  return (
                                    <span className="rounded-[4px] bg-black/68 px-1 py-0.2 font-mono text-[9px] leading-tight font-medium text-white tabular-nums backdrop-blur-[2px]">
                                      {`${Math.floor(clampedSec / 60)}:${String(clampedSec % 60).padStart(2, '0')}`}
                                    </span>
                                  );
                                })()}
                              </span>
                            </>
                          ) : (
                            <img
                              src={item.objectUrl}
                              alt={item.file.name}
                              draggable={false}
                              className="h-full w-full object-cover transition-transform duration-200 group-hover/att:scale-105"
                            />
                          )}
                          <span className="pointer-events-none absolute inset-0 flex items-center justify-center bg-black/0 text-white opacity-0 transition-all duration-150 group-hover/att:bg-black/26 group-hover/att:opacity-100">
                            <ZoomIn className="h-3.5 w-3.5 drop-shadow-xs" strokeWidth={2} />
                          </span>
                        </button>
                      )}

                      <button
                        type="button"
                        onClick={(ev) => {
                          ev.stopPropagation();
                          removeAttachmentById(item.id);
                        }}
                        aria-label={`Remove ${item.file.name}`}
                        className="absolute -top-1.5 -right-1.5 z-10 inline-flex h-[18px] w-[18px] items-center justify-center rounded-full border border-white/25 bg-cta text-cta-fg opacity-100 shadow-lm-sm transition-all duration-150 sm:opacity-0 sm:group-hover/att:opacity-100 hover:scale-105 focus-visible:opacity-100 cursor-pointer"
                      >
                        <X className="h-2.5 w-2.5" strokeWidth={2.4} />
                      </button>
                    </div>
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
                  className={`relative z-10 block max-h-[168px] min-h-[48px] w-full resize-none overflow-y-auto bg-transparent p-0 text-[15px] leading-[1.6] text-fg outline-none placeholder:text-fg-faint ${
                    hasHomeClearable ? 'pr-7' : ''
                  }`}
                />
              </div>

              {/* Bottom Composer Toolbar */}
              <div className="mt-3 flex flex-wrap items-center gap-x-1.5 gap-y-1.5 cursor-default">
                {isAuthenticated ? (
                  <div ref={plusRef} className="relative">
                    {plusOpen && (
                      <div
                        style={{ zIndex: LAYERS.INLINE_POPOVER }}
                        className="lumen-anim-popover absolute top-[calc(100%+8px)] left-0 w-60 rounded-[12px] border border-line-strong bg-elevated p-1 text-[12px] text-fg shadow-lm-lg"
                      >
                        <button
                          type="button"
                          onClick={() => {
                            setPlusOpen(false);
                            homeUploadInputRef.current?.click();
                          }}
                          className="flex w-full items-center gap-2.5 rounded-[8px] px-2.5 py-2 text-left font-medium transition-colors hover:bg-control cursor-pointer"
                        >
                          <Paperclip
                            className="h-4 w-4 shrink-0 text-fg-muted"
                            strokeWidth={1.75}
                          />
                          <span>{t.home.attachLabel}</span>
                        </button>
                        <div className="my-1 border-t border-line" />
                        <McpPlusMenuSection onCloseMenu={() => setPlusOpen(false)} />
                      </div>
                    )}
                    <button
                      type="button"
                      aria-haspopup="menu"
                      aria-expanded={plusOpen}
                      aria-label={
                        locale === 'en'
                          ? 'Attach files or manage MCP connectors'
                          : locale === 'zh-TW'
                            ? '新增附件或外部連接器'
                            : '添加附件或外部连接器'
                      }
                      onClick={() => {
                        setPlusOpen((v) => !v);
                        setModelOpen(false);
                        setThinkingOpen(false);
                        setMediaTierOpen(false);
                        setGenModeOpen(false);
                      }}
                      title={
                        locale === 'en'
                          ? 'Attach files or manage MCP connectors'
                          : locale === 'zh-TW'
                            ? '新增附件或外部連接器'
                            : '添加附件或外部连接器'
                      }
                      className={`flex h-7 w-7 items-center justify-center rounded-full border transition-colors cursor-pointer ${
                        plusOpen
                          ? 'border-line-strong bg-panel text-fg'
                          : 'border-line bg-control/70 text-fg-muted hover:border-line-strong hover:bg-panel hover:text-fg'
                      }`}
                    >
                      <Plus className="h-3.5 w-3.5 shrink-0" strokeWidth={1.75} aria-hidden="true" />
                    </button>
                  </div>
                ) : (
                  <button
                    type="button"
                    onClick={() => homeUploadInputRef.current?.click()}
                    title={attachTooltip}
                    className="inline-flex h-7 items-center gap-1.5 rounded-full px-2.5 text-[12px] font-medium text-fg-muted transition-colors hover:bg-control/85 hover:text-fg cursor-pointer"
                  >
                    <Paperclip className="h-3.5 w-3.5 shrink-0" strokeWidth={1.75} aria-hidden="true" />
                    <span className="hidden sm:inline">{t.home.attachLabel}</span>
                  </button>
                )}

                <div className="flex-1" />

                <div className="ml-auto flex flex-wrap items-center justify-end gap-1.5">
                  {/* Agent Base Model Dropdown */}
                  <div ref={modelRef} className="relative">
                    <button
                      type="button"
                      aria-haspopup="listbox"
                      aria-expanded={modelOpen}
                      title={
                        locale === 'en'
                          ? `Base model: ${activeModelOption.label} (${activeModelOption.descEn})`
                          : locale === 'zh-TW'
                            ? `Agent 底座模型：${activeModelOption.label}（${activeModelOption.descTw}）`
                            : `Agent 底座模型：${activeModelOption.label}（${activeModelOption.desc}）`
                      }
                      onClick={() => {
                        setModelOpen((v) => !v);
                        setPlusOpen(false);
                        setThinkingOpen(false);
                        setMediaTierOpen(false);
                        setGenModeOpen(false);
                      }}
                      className="inline-flex h-7 items-center gap-1 rounded-full border border-line bg-control/70 px-3 text-[12px] font-medium whitespace-nowrap text-fg-muted transition-colors hover:border-line-strong hover:bg-panel hover:text-fg aria-expanded:border-line-strong aria-expanded:bg-panel aria-expanded:text-fg cursor-pointer"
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
                        className="lumen-anim-popover absolute top-[calc(100%+8px)] left-0 flex max-w-[calc(100vw-32px)] min-w-[192px] flex-col gap-0.5 rounded-[16px] border border-line-strong/85 bg-elevated p-1.5 shadow-lm-lg"
                      >
                        {AGENT_MODEL_OPTIONS.map((opt) => {
                          const isSelected = opt.id === agentModel;
                          const optConfigured =
                            !isAuthenticated ||
                            !providerStatus.loaded ||
                            isAgentProviderConfigured(opt.id, providerStatus);
                          const descText =
                            locale === 'en'
                              ? opt.descEn
                              : locale === 'zh-TW'
                                ? opt.descTw
                                : opt.desc;
                          const unconfiguredBadgeText =
                            locale === 'en'
                              ? 'Key required'
                              : locale === 'zh-TW'
                                ? '需配 Key'
                                : '需配 Key';
                          return (
                            <button
                              key={opt.id}
                              type="button"
                              role="option"
                              aria-selected={isSelected}
                              title={descText}
                              onClick={() => {
                                setAgentModel(opt.id);
                                setModelOpen(false);
                              }}
                              className={`flex w-full items-center justify-between gap-2.5 rounded-[6px] px-2.5 py-1.5 text-left transition-colors cursor-pointer ${
                                isSelected ? 'bg-control' : 'hover:bg-hover'
                              }`}
                            >
                              <span
                                className={`text-[12px] whitespace-nowrap ${
                                  isSelected ? 'font-semibold text-fg' : 'font-medium text-fg'
                                }`}
                              >
                                {opt.label}
                              </span>
                              <span className="flex shrink-0 items-center gap-1.5">
                                {!optConfigured && (
                                  <span className="rounded-[4px] border border-warn/30 bg-warn/10 px-1 py-0.2 text-[10px] font-medium text-warn">
                                    {unconfiguredBadgeText}
                                  </span>
                                )}
                                {isSelected && (
                                  <Check
                                    className="h-3.5 w-3.5 shrink-0 text-accent"
                                    strokeWidth={1.75}
                                    aria-hidden="true"
                                  />
                                )}
                              </span>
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
                      title={
                        locale === 'en'
                          ? `Thinking intensity: ${activeThinkingOption.labelEn} (${activeThinkingOption.descEn})`
                          : locale === 'zh-TW'
                            ? `思考強度：${activeThinkingOption.labelTw}（${activeThinkingOption.descTw}）`
                            : `思考强度：${activeThinkingOption.label}（${activeThinkingOption.desc}）`
                      }
                      onClick={() => {
                        setThinkingOpen((v) => !v);
                        setPlusOpen(false);
                        setModelOpen(false);
                        setMediaTierOpen(false);
                        setGenModeOpen(false);
                      }}
                      className="inline-flex h-7 items-center gap-1.5 rounded-full border border-line bg-control/70 px-3 text-[12px] font-medium whitespace-nowrap text-fg-muted transition-colors hover:border-line-strong hover:bg-panel hover:text-fg aria-expanded:border-line-strong aria-expanded:bg-panel aria-expanded:text-fg cursor-pointer"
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
                        className="lumen-anim-popover absolute top-[calc(100%+8px)] right-0 flex max-w-[calc(100vw-32px)] min-w-[192px] flex-col gap-0.5 rounded-[16px] border border-line-strong/85 bg-elevated p-1.5 shadow-lm-lg sm:right-auto sm:left-0"
                      >
                        {AGENT_THINKING_OPTIONS.map((opt) => {
                          const isSelected = opt.id === agentThinkingEffort;
                          const label =
                            locale === 'en'
                              ? opt.labelEn
                              : locale === 'zh-TW'
                                ? opt.labelTw
                                : opt.label;
                          const descText =
                            locale === 'en'
                              ? opt.descEn
                              : locale === 'zh-TW'
                                ? opt.descTw
                                : opt.desc;
                          return (
                            <button
                              key={opt.id}
                              type="button"
                              role="option"
                              aria-selected={isSelected}
                              title={descText}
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
                        setPlusOpen(false);
                        setModelOpen(false);
                        setThinkingOpen(false);
                        setGenModeOpen(false);
                      }}
                      title={
                        locale === 'en'
                          ? `${activeMediaTierOption.labelEn}: ${activeMediaTierOption.descEn}`
                          : locale === 'zh-TW'
                            ? `出片檔位：${activeMediaTierOption.labelTw}（${activeMediaTierOption.descTw}）`
                            : `出片档位：${activeMediaTierOption.label}（${activeMediaTierOption.desc}）`
                      }
                      className={`inline-flex h-7 items-center gap-1.5 rounded-full border px-3 text-[12px] font-medium whitespace-nowrap transition-colors cursor-pointer ${
                        activeMediaTierOption.id === 'economy'
                          ? 'border-ok/35 bg-ok/10 text-ok hover:bg-ok/16'
                          : 'border-line bg-control/70 text-fg-muted hover:border-line-strong hover:bg-panel hover:text-fg aria-expanded:border-line-strong aria-expanded:bg-panel aria-expanded:text-fg'
                      }`}
                    >
                      {activeMediaTierOption.id === 'economy' ? (
                        <Zap className="h-3.5 w-3.5 shrink-0" strokeWidth={1.75} aria-hidden="true" />
                      ) : activeMediaTierOption.id === 'quality' ? (
                        <Gem
                          className="h-3.5 w-3.5 shrink-0 text-fg-muted"
                          strokeWidth={1.75}
                          aria-hidden="true"
                        />
                      ) : (
                        <Layers
                          className="h-3.5 w-3.5 shrink-0 text-accent"
                          strokeWidth={1.75}
                          aria-hidden="true"
                        />
                      )}
                      <span className="hidden sm:inline">
                        {locale === 'en'
                          ? `Media · ${activeMediaTierOption.shortLabelEn}`
                          : locale === 'zh-TW'
                            ? `出片 · ${activeMediaTierOption.shortLabelTw}`
                            : `出片 · ${activeMediaTierOption.shortLabel}`}
                      </span>
                    </button>

                    {mediaTierOpen && (
                      <div
                        role="listbox"
                        aria-label={
                          locale === 'en'
                            ? 'Media quality tier'
                            : locale === 'zh-TW'
                              ? '出片檔位'
                              : '出片档位'
                        }
                        style={{ zIndex: LAYERS.INLINE_POPOVER }}
                        className="lumen-anim-popover absolute top-[calc(100%+8px)] right-0 flex max-w-[calc(100vw-32px)] min-w-[192px] flex-col gap-0.5 rounded-[16px] border border-line-strong/85 bg-elevated p-1.5 shadow-lm-lg sm:right-auto sm:left-0"
                      >
                        {MEDIA_QUALITY_TIER_OPTIONS.map((opt) => {
                          const isSelected = opt.id === mediaQualityTier;
                          const labelText =
                            locale === 'en'
                              ? opt.labelEn
                              : locale === 'zh-TW'
                                ? opt.labelTw
                                : opt.label;
                          const descText =
                            locale === 'en'
                              ? opt.descEn
                              : locale === 'zh-TW'
                                ? opt.descTw
                                : opt.desc;
                          return (
                            <button
                              key={opt.id}
                              type="button"
                              role="option"
                              aria-selected={isSelected}
                              title={descText}
                              onClick={() => handleSelectHomeMediaTier(opt.id)}
                              className={`flex w-full items-center justify-between gap-3 rounded-[6px] px-2.5 py-1.5 text-left transition-colors cursor-pointer ${
                                isSelected ? 'bg-control' : 'hover:bg-hover'
                              }`}
                            >
                              <span
                                className={`inline-flex items-center gap-2 text-[12px] whitespace-nowrap ${
                                  isSelected ? 'font-semibold text-fg' : 'font-medium text-fg'
                                }`}
                              >
                                {opt.id === 'economy' ? (
                                  <Zap
                                    className="h-3.5 w-3.5 shrink-0 text-ok"
                                    strokeWidth={1.75}
                                    aria-hidden="true"
                                  />
                                ) : opt.id === 'quality' ? (
                                  <Gem
                                    className="h-3.5 w-3.5 shrink-0 text-fg-muted"
                                    strokeWidth={1.75}
                                    aria-hidden="true"
                                  />
                                ) : (
                                  <Layers
                                    className="h-3.5 w-3.5 shrink-0 text-accent"
                                    strokeWidth={1.75}
                                    aria-hidden="true"
                                  />
                                )}
                                <span>{labelText}</span>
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

                  {/* Media Generation Confirmation Mode Dropdown */}
                  <div ref={genModeRef} className="relative">
                    <button
                      type="button"
                      aria-haspopup="listbox"
                      aria-expanded={genModeOpen}
                      onClick={() => {
                        setGenModeOpen((v) => !v);
                        setPlusOpen(false);
                        setModelOpen(false);
                        setThinkingOpen(false);
                        setMediaTierOpen(false);
                      }}
                      title={
                        locale === 'en'
                          ? `Execution confirmation: ${activeGenModeOption.labelEn} (${activeGenModeOption.descEn})`
                          : locale === 'zh-TW'
                            ? `執行確認模式：${activeGenModeOption.labelTw}（${activeGenModeOption.descTw}）`
                            : `执行确认模式：${activeGenModeOption.label}（${activeGenModeOption.desc}）`
                      }
                      className={`inline-flex h-7 items-center gap-1.5 rounded-full border px-2.5 text-[12px] font-medium whitespace-nowrap transition-colors cursor-pointer ${
                        activeGenModeOption.id === 'auto'
                          ? 'border-warn/35 bg-warn/10 text-warn hover:bg-warn/16'
                          : 'border-line bg-control/70 text-fg-muted hover:border-line-strong hover:bg-panel hover:text-fg aria-expanded:border-line-strong aria-expanded:bg-panel aria-expanded:text-fg'
                      }`}
                    >
                      {renderGenModeIcon(activeGenModeOption.id, activeGenModeOption.id === 'smart')}
                      <span className="hidden sm:inline">{activeGenModeShortText}</span>
                    </button>

                    {genModeOpen && (
                      <div
                        role="listbox"
                        aria-label={
                          locale === 'en'
                            ? 'Media generation confirmation mode'
                            : locale === 'zh-TW'
                              ? '媒體生成確認模式'
                              : '媒体生成确认模式'
                        }
                        style={{ zIndex: LAYERS.INLINE_POPOVER }}
                        className="lumen-anim-popover absolute top-[calc(100%+8px)] right-0 flex max-w-[calc(100vw-32px)] min-w-[192px] flex-col gap-0.5 rounded-[16px] border border-line-strong/85 bg-elevated p-1.5 shadow-lm-lg"
                      >
                        {GENERATION_MODE_OPTIONS.map((opt) => {
                          const isSelected = opt.id === generationMode;
                          const labelText =
                            locale === 'en'
                              ? opt.labelEn
                              : locale === 'zh-TW'
                                ? opt.labelTw
                                : opt.label;
                          const descText =
                            locale === 'en'
                              ? opt.descEn
                              : locale === 'zh-TW'
                                ? opt.descTw
                                : opt.desc;
                          return (
                            <button
                              key={opt.id}
                              type="button"
                              role="option"
                              aria-selected={isSelected}
                              title={descText}
                              onClick={() => handleSelectHomeGenMode(opt.id)}
                              className={`flex w-full items-center justify-between gap-3 rounded-[6px] px-2.5 py-1.5 text-left transition-colors cursor-pointer ${
                                isSelected ? 'bg-control' : 'hover:bg-hover'
                              }`}
                            >
                              <span
                                className={`inline-flex items-center gap-2 text-[12px] whitespace-nowrap ${
                                  isSelected ? 'font-semibold text-fg' : 'font-medium text-fg'
                                }`}
                              >
                                {renderGenModeIcon(opt.id, true)}
                                <span>{labelText}</span>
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
                    className={`inline-flex h-7 items-center gap-1.5 rounded-full border px-3 text-[12px] font-medium whitespace-nowrap transition-colors cursor-pointer ${
                      agentWebSearch
                        ? 'border-accent/35 bg-accent-soft text-accent'
                        : 'border-line bg-control/70 text-fg-muted hover:border-line-strong hover:bg-panel hover:text-fg'
                    }`}
                  >
                    <Globe className="h-3.5 w-3.5 shrink-0" strokeWidth={1.75} aria-hidden="true" />
                    <span className="hidden sm:inline">{t.home.smartSearch}</span>
                  </button>

                  {/* Primary Submit Capsule Button (Obsidian Ink / Pure Alabaster) */}
                  <button
                    type="submit"
                    disabled={submitting}
                    aria-label={t.home.sendAria}
                    className="lm-press ml-1 inline-flex h-8 w-8 shrink-0 items-center justify-center rounded-full bg-cta text-cta-fg shadow-lm-cta transition-all hover:bg-cta-hover disabled:pointer-events-none disabled:opacity-45 cursor-pointer"
                  >
                    <ArrowUp className="h-4 w-4" strokeWidth={2} aria-hidden="true" />
                  </button>
                </div>
              </div>
            </form>

            {/* Floating Capsule Scene Preset Chips */}
            <div className="relative z-10 mt-4 flex flex-wrap items-center justify-center gap-2">
              {t.home.presets.map((preset) => (
                <button
                  key={preset.id}
                  type="button"
                  onClick={() => handleSelectPreset(preset.prompt)}
                  className="inline-flex h-7 items-center rounded-full border border-line bg-white/75 dark:bg-panel/72 px-3.5 text-[12px] font-medium whitespace-nowrap text-fg-muted shadow-lm-sm backdrop-blur-md transition-all duration-150 hover:-translate-y-0.5 hover:border-line-strong hover:bg-panel hover:text-fg cursor-pointer"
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
                  className="lm-home-recent-in group flex w-full flex-col items-center justify-center rounded-[16px] border border-dashed border-line-strong bg-white/65 dark:bg-panel/55 px-6 py-9 text-center shadow-lm-sm backdrop-blur-md transition-all duration-150 hover:border-fg-faint hover:bg-panel disabled:pointer-events-none disabled:opacity-50 cursor-pointer"
                >
                  <span className="mb-2.5 inline-flex h-9 w-9 items-center justify-center rounded-full border border-line bg-panel text-fg-muted shadow-lm-sm transition-colors group-hover:text-fg">
                    <Plus className="h-4 w-4" strokeWidth={1.75} aria-hidden="true" />
                  </span>
                  <span className="text-[13px] font-medium text-fg">{t.home.newProject}</span>
                </button>
              ) : (
                <div className="lm-home-recent-in grid grid-cols-1 gap-4 sm:grid-cols-3">
                  {recentCanvases.slice(0, 3).map((cvs) => {
                    const isOpeningThis = openingCanvasId === cvs.id;
                    return (
                    <button
                      key={cvs.id}
                      type="button"
                      disabled={Boolean(openingCanvasId)}
                      onPointerEnter={() => {
                        void preloadCanvasStudioChunks().catch(() => {});
                      }}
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
                      className="group flex min-w-0 flex-col text-left cursor-pointer disabled:cursor-wait"
                    >
                      <div className="relative w-full overflow-hidden rounded-[14px] border border-line bg-panel shadow-lm-sm transition-all duration-200 group-hover:-translate-y-0.5 group-hover:border-line-strong group-hover:shadow-lm-md">
                        <div
                          style={
                            cvs.cover_url
                              ? {
                                  backgroundImage: `url("${cvs.cover_url.trim().replace(/[\r\n\0]/g, '').replace(/\\/g, '\\\\').replace(/"/g, '\\"')}")`,
                                  backgroundSize: 'cover',
                                  backgroundPosition: 'center',
                                }
                              : { background: getCanvasCoverGradient(cvs.id) }
                          }
                          className="aspect-[16/10] w-full transition-transform duration-300 ease-out group-hover:scale-[1.025]"
                        />
                        {isOpeningThis && (
                          <div className="absolute inset-0 flex items-center justify-center bg-panel/45 backdrop-blur-[2px]">
                            <Loader2 className="h-5 w-5 animate-spin text-fg" />
                          </div>
                        )}
                      </div>
                      <div className="mt-2 truncate text-[13px] font-medium text-fg">
                        {cvs.title || t.workspace.untitledCanvas}
                      </div>
                      <div className="mt-0.5 truncate text-[12px] text-fg-faint tabular-nums">
                        {t.home.editedPrefix} {formatRelativeTime(cvs.updated_at, locale)}
                      </div>
                    </button>
                    );
                  })}
                </div>
              )}
            </section>
          )}
        </main>
        <div aria-hidden="true" className="flex-1 shrink-0" />
      </div>

      {/* Fullscreen Lightbox Preview with Wheel Zoom & Multi-Asset Carousel */}
      {(everPreviewed || previewIdx !== null) && (
        <Suspense fallback={null}>
          <MediaLightboxModal
            open={previewIdx !== null}
            index={previewIdx ?? 0}
            items={lightboxItems}
            onIndexChange={(nextIdx) => {
              setPreviewIdx((cur) => (cur === null ? null : nextIdx));
            }}
            onClose={() => setPreviewIdx(null)}
          />
        </Suspense>
      )}
    </div>
  );
}
