import { currentImport, forgetImport } from '@/lib/homeImport';
import { agentSetupHint } from '@/lib/agentSetup';
import { useCopy } from '@/lib/localeText';
import { REDUCED_MOTION, prefersReducedMotion } from '@/lib/motion';
import { keepRemovalFocus } from '@/lib/removalFocus';
import { Image as ImageIcon } from 'lucide-react';
import {
  type FormEvent,
  lazy,
  Suspense,
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from 'react';
import {
  ArrowRight,
  ArrowUp,
  Check,
  ChevronDown,
  Clapperboard,
  FastForward,
  Film,
  Gauge,
  Gem,
  Globe,
  Hand,
  Hash,
  Layers,
  Loader2,
  Music,
  Palette,
  Paperclip,
  Play,
  Plus,
  Scissors,
  ShieldCheck,
  ShoppingBag,
  Sparkles,
  UserRound,
  Wand2,
  X,
  Zap,
  ZoomIn,
} from 'lucide-react';
import type { MediaLightboxItem } from '@/components/common/MediaLightboxModal';
import { McpPlusMenuSection } from '@/components/common/McpPlusMenuSection';
import {
  detectHashStyleAtCursor,
  type HashStyleMatch,
  spliceHashStyleQuery,
  StyleMentionMenu,
  type StyleMentionMenuHandle,
} from '@/components/common/StyleMentionMenu';
import { warmStyleMentionCache } from '@/store/styleMentionCache';
import { TopNavBar } from '@/components/common/TopNavBar';
import { HomeAuroraCanvas } from '@/components/home/HomeAuroraCanvas';
import { Button, Skeleton } from '@/components/ui';
import {
  isAgentProviderConfigured,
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
import {
  clearHomeDraft, draftKey, getHomeFiles, guestHomeKey, readDraft, readGuestDraft,
  remainingAttachmentNames, saveDraft, saveGuestDraft, setHomeFiles,
} from '@/store/tabDrafts';
import { useAuthStore, type PendingIntent } from '@/store/useAuthStore';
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
import type { CanvasSummary, SelectedStyleRef, StyleCardItem } from '@/types/canvas';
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
  // A late /auth/me response may correct the cached identity for the same login.
  // Only text composed here from a blank field survives that correction.
  const userId = useAuthStore((s) => s.user?.id);
  const live = useRef<{ token: string; text: string } | null>(null);
  return <HomeEditor key={userId ?? 'guest'} live={live} />;
}

function HomeEditor({ live }: { live: { current: { token: string; text: string } | null } }) {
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

  const { locale, t } = useI18n();

  const hasWarmCache = Boolean(
    isAuthenticated && currentUserId && cachedHomeRecent?.userId === currentUserId,
  );

  const homeKey = draftKey('home') || guestHomeKey;
  const [saved, setSaved] = useState<Partial<Extract<PendingIntent, { type: 'submit_prompt' }>> | null>(() => homeKey === guestHomeKey
    ? readGuestDraft()
    : readDraft<Extract<PendingIntent, { type: 'submit_prompt' }>>(homeKey));
  const [resumeImport, setResumeImport] = useState(currentImport);
  const savedCount = resumeImport?.items.filter(item => item.saved).length ?? 0;
  const remaining = (resumeImport?.items.length ?? 0) - savedCount;
  const [importDraft, setImportDraft] = useState(() => saved?.importOnly === true);
  const [prompt, setPrompt] = useState(() => typeof saved?.prompt === 'string'
    ? saved.prompt : token && live.current?.token === token ? live.current.text : '');
  const [missing, setMissing] = useState<string[]>(() =>
    Array.isArray(saved?.fileNames) ? saved.fileNames.filter((name) => typeof name === 'string') : []);
  const [draftMode, setDraftMode] = useState(
    saved?.generationMode === 'smart' || saved?.generationMode === 'manual' || saved?.generationMode === 'auto'
      ? saved.generationMode : undefined,
  );
  const generationMode = draftMode ?? resolveEffectiveGenerationMode(undefined, undefined, prefGenerationMode);
  const [isComposing, setIsComposing] = useState(false);
  const [isInputFocused, setIsInputFocused] = useState(false);
  const [selectedStyleRefs, setSelectedStyleRefs] = useState<SelectedStyleRef[]>(() =>
    Array.isArray(saved?.styleRefs)
      ? saved.styleRefs.filter((s) => typeof s?.style_id === 'string' && typeof s.title === 'string').slice(0, 3)
      : [],
  );
  const [hashMatch, setHashMatch] = useState<HashStyleMatch | null>(null);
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
  // Position the caret with the committed text. Waiting for the next animation
  // frame can erase a user's subsequent selection or move focus out of setup.
  const pendingCaret = useRef<{ text: string; offset: number } | null>(null);
  const insertPrompt = useCallback((text: string, offset = text.length) => {
    pendingCaret.current = { text, offset };
    setPrompt(text);
  }, []);
  useLayoutEffect(() => {
    const caret = pendingCaret.current;
    pendingCaret.current = null;
    const el = promptInputRef.current;
    if (!caret || !el || el.value !== caret.text) return;
    el.focus();
    el.setSelectionRange(caret.offset, caret.offset);
  }, [prompt]);

  const styleMenuRef = useRef<StyleMentionMenuHandle | null>(null);
  const styleMenuWrapRef = useRef<HTMLDivElement | null>(null);
  const homeUploadInputRef = useRef<HTMLInputElement | null>(null);
  const plusRef = useRef<HTMLDivElement | null>(null);
  const modelRef = useRef<HTMLDivElement | null>(null);
  const thinkingRef = useRef<HTMLDivElement | null>(null);
  const mediaTierRef = useRef<HTMLDivElement | null>(null);
  const genModeRef = useRef<HTMLDivElement | null>(null);

  // Reset composer defaults on mount while preserving user's saved default thinking effort
  useEffect(() => {
    if (saved) {
      const prefs = usePreferencesStore.getState();
      const effort = saved.thinkingEffort;
      if (effort === 'auto' || effort === 'none' || effort === 'low' || effort === 'high' || effort === 'max') {
        prefs.setAgentThinkingEffort(effort);
      }
      if (typeof saved.webSearch === 'boolean') prefs.setAgentWebSearch(saved.webSearch);
      const model = saved.modelId;
      if (model === 'deepseek:deepseek-flash' || model === 'deepseek:deepseek-v4-pro' ||
          model === 'volcengine:doubao-seed-evolving') prefs.setAgentModel(model);
      return;
    }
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

  useLayoutEffect(() => {
    live.current = token && !saved ? { token, text: prompt } : null;
  }, [live, token, saved, prompt]);

  useEffect(() => {
    if (!isAuthenticated) return;
    warmStyleMentionCache();
    return scheduleIdleStudioPreload();
  }, [isAuthenticated, currentUserId]);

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
    if (
      !plusOpen &&
      !modelOpen &&
      !thinkingOpen &&
      !mediaTierOpen &&
      !genModeOpen &&
      !hashMatch
    ) {
      return;
    }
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
      if (
        hashMatch &&
        styleMenuWrapRef.current &&
        !styleMenuWrapRef.current.contains(tgt) &&
        promptInputRef.current !== tgt
      ) {
        setHashMatch(null);
      }
    };
    window.addEventListener('pointerdown', handlePointerDown, true);
    return () => {
      window.removeEventListener('pointerdown', handlePointerDown, true);
    };
  }, [plusOpen, modelOpen, thinkingOpen, mediaTierOpen, genModeOpen, hashMatch]);

  // Auto-resize hero textarea up to 168px
  useEffect(() => {
    const el = promptInputRef.current;
    if (!el) return;
    el.style.height = 'auto';
    const nextHeight = Math.min(168, Math.max(48, el.scrollHeight));
    el.style.height = `${nextHeight}px`;
  }, [prompt]);

  // Typewriter cycling animation (pauses cleanly on focus so native caret never collides with animated caret)
  const [reducedMotion, setReducedMotion] = useState(prefersReducedMotion);
  useEffect(() => {
    const media = window.matchMedia?.(REDUCED_MOTION);
    if (!media) return;
    const update = () => setReducedMotion(media.matches);
    update();
    media.addEventListener?.('change', update);
    return () => media.removeEventListener?.('change', update);
  }, []);
  const canSuggest = !prompt && !isComposing && !importDraft && !missing.length &&
    !attachedFiles.length && !selectedStyleRefs.length;
  const showExample = canSuggest && !isInputFocused;
  const copy = useCopy();
  const [moreScenes, setMoreScenes] = useState(false);
  const starters = useMemo(() => [
    { id: 'image', label: copy('图像','圖像','Image'), prompt: copy('画一座雨夜的车站，给我两版配色，保留原图。','畫一座雨夜的車站，給我兩版配色，保留原圖。','Draw a station on a rainy night in two color palettes. Keep the original.') },
    { id: 'audio', label: copy('音频','音訊','Audio'), prompt: copy('为雨夜的车站做一段环境声，保留雨声和远处列车的声音。','為雨夜的車站做一段環境聲，保留雨聲和遠處列車的聲音。','Create a station soundscape with rain and a distant train.') },
    { id: 'video', label: copy('视频','影片','Video'), prompt: copy('做一个雨夜车站的短镜头，镜头缓慢推向亮着灯的窗户。','做一個雨夜車站的短鏡頭，鏡頭緩慢推向亮著燈的窗戶。','Create a short night shot at a rainy station, moving slowly toward a lit window.') },
  ], [copy]);
  const currentExample = starters[phraseIdx % starters.length].prompt;
  const exampleText = reducedMotion ? currentExample : typedText;

  useEffect(() => {
    if (reducedMotion || !showExample) return;

    let timer: number;

    if (phase === 'typing') {
      if (typedText.length < currentExample.length) {
        timer = window.setTimeout(() => {
          setTypedText(currentExample.slice(0, typedText.length + 1));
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
          setTypedText(currentExample.slice(0, typedText.length - 1));
        }, DELETE_SPEED_MS);
      } else {
        timer = window.setTimeout(() => {
          setPhase('pausing');
        }, PAUSE_BETWEEN_PROMPTS_MS);
      }
    } else if (phase === 'pausing') {
      setPhraseIdx((idx) => (idx + 1) % starters.length);
      setPhase('typing');
    }

    return () => window.clearTimeout(timer);
  }, [reducedMotion, showExample, starters.length, currentExample, typedText, phase]);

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
    setDraftMode(undefined);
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

  const hasHomeClearable =
    prompt.length > 0 || attachedItems.length > 0 || selectedStyleRefs.length > 0 || missing.length > 0;
  const handleClearHomeComposer = useCallback(() => {
    setMissing([]);
    setImportDraft(false);
    setDraftMode(undefined);
    setPrompt('');
    setSelectedStyleRefs([]);
    setHashMatch(null);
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

  const handleSelectHomeStyleCard = useCallback(
    (card: StyleCardItem) => {
      const styleRef: SelectedStyleRef = {
        style_id: card.style_id,
        title: card.title,
        kind: card.kind,
        space_type: card.space_type,
        default_ratio: card.default_ratio ?? null,
      };
      setSelectedStyleRefs((prev) => {
        if (prev.some((s) => s.style_id === styleRef.style_id)) {
          useRuntimeStore
            .getState()
            .showToast(
              locale === 'en'
                ? `Style "${styleRef.title}" is already attached`
                : `已挂载风格「${styleRef.title}」`,
              'info',
            );
          return prev;
        }
        if (prev.length >= 3) {
          useRuntimeStore
            .getState()
            .showToast(
              locale === 'en'
                ? 'Up to 3 style/format cards per turn'
                : '单轮最多挂载 3 张风格/体裁卡',
              'warning',
            );
          return prev;
        }
        return [...prev, styleRef];
      });
      if (hashMatch) {
        const spliced = spliceHashStyleQuery(prompt, hashMatch);
        insertPrompt(spliced.nextText, spliced.nextCaret);
        setHashMatch(null);
      } else {
        setHashMatch(null);
        requestAnimationFrame(() => {
          promptInputRef.current?.focus();
        });
      }
    },
    [hashMatch, locale, prompt, insertPrompt],
  );

  const handleOpenHomeHashMenu = useCallback(() => {
    const el = promptInputRef.current;
    if (!el) return;
    const caret = el.selectionStart ?? prompt.length;
    const before = prompt.slice(0, caret);
    const after = prompt.slice(caret);
    const needsSpace = before.length > 0 && !/[\s,，。；;：:、!(（[{]$/.test(before);
    const insertStr = `${needsSpace ? ' ' : ''}#`;
    const nextPrompt = `${before}${insertStr}${after}`;
    const nextCaret = before.length + insertStr.length;
    insertPrompt(nextPrompt, nextCaret);
    setHashMatch(detectHashStyleAtCursor(nextPrompt, nextCaret));
  }, [prompt, insertPrompt]);

  const adoptCurrentRotatingPrompt = useCallback(() => {
    if (!canSuggest || !currentExample) return;
    const cleanPhrase = currentExample.replace(/(?:…|\.{2,})\s*$/, '').trim();
    if (!cleanPhrase) return;
    insertPrompt(cleanPhrase);
    setHashMatch(null);
  }, [canSuggest, currentExample, insertPrompt]);

  const appendValidFiles = (incoming: File[], restoring = false) => {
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
        setMissing((names) => {
          // Subtract only hydrated files, also when React replays the mount effect.
          const original = restoring && Array.isArray(saved?.fileNames)
            ? saved.fileNames.filter((name) => typeof name === 'string') : names;
          return remainingAttachmentNames(original, created.map(({ file }) => file));
        });
        const next = [...prev, ...created];
        attachedItemsRef.current = next;
        setAttachedItems(next);
      }
    }
  };

  // Keep File objects in memory across navigation. A hard reload needs a fresh user selection.
  useEffect(() => {
    if (homeKey === guestHomeKey && useAuthStore.getState().pendingIntent?.type === 'submit_prompt') {
      // Browser Back must cancel automatic continuation just like the in-page Back button.
      setPendingIntent(null);
    }
    const files = saved ? getHomeFiles(homeKey) : [];
    if (files.length) {
      attachedItemsRef.current = [];
      appendValidFiles(files, true);
    }
  }, [homeKey]);
  useEffect(() => {
    if (homeKey !== (draftKey('home') || guestHomeKey) || attachedItemsRef.current !== attachedItems) return;
    if (homeKey === guestHomeKey && !saved) return;
    if (!prompt && !attachedFiles.length && !missing.length && !selectedStyleRefs.length) {
      // Clearing the draft ends guest recovery. A fresh prompt is private until submitted.
      if (saved) setSaved(null);
      clearHomeDraft(homeKey);
      return;
    }
    setHomeFiles(homeKey, attachedFiles);
    const fileNames = [...attachedFiles.map((f) => f.name), ...missing];
    if (homeKey === guestHomeKey) {
      saveGuestDraft({ prompt, fileNames, importOnly: importDraft, generationMode }, false);
      return;
    }
    saveDraft(homeKey, { prompt, fileNames, importOnly: importDraft,
      styleRefs: selectedStyleRefs, modelId: agentModel, thinkingEffort: agentThinkingEffort,
      webSearch: agentWebSearch, generationMode });
  }, [homeKey, saved, importDraft, prompt, attachedItems, attachedFiles, missing, selectedStyleRefs, agentModel,
    agentThinkingEffort, agentWebSearch, generationMode]);

  const executeHomeSubmitRef = useRef<(bypassByok?: boolean) => Promise<void>>(async () => {});

  const executeHomeSubmit = async (bypassByok = false, importOnly = importDraft) => {
    if (submitting) return;
    if (importOnly && !attachedFiles.length && !missing.length) {
      useRuntimeStore.getState().showToast(copy('请先添加要导入的素材', '請先加入要匯入的素材', 'Add files to import'), 'warning');
      return;
    }
    if (missing.length) {
      useRuntimeStore.getState().showToast(copy('请重新添加附件或移除缺失引用', '請重新加入附件或移除遺失引用',
        'Reattach or remove the missing files'), 'warning');
      return;
    }
    const trimmed = prompt.trim();
    const hasPayload = Boolean(
      trimmed || attachedFiles.length > 0 || selectedStyleRefs.length > 0,
    );

    if (!isAuthenticated) {
      if (hasPayload) {
        setHomeFiles(guestHomeKey, attachedFiles);
        saveGuestDraft({ prompt, importOnly, generationMode, fileNames: attachedFiles.map(file => file.name) }, true);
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
          prompt: importOnly ? trimmed : trimmed || fallbackPrompt,
          importOnly,
          attachedName: attachedFiles[0]?.name ?? null,
          uploadedFiles: attachedFiles.length > 0 ? [...attachedFiles] : undefined,
          modelId: agentModel,
          modelLabel: activeModelOption.displayLabel || activeModelOption.label,
          thinkingEffort: agentThinkingEffort,
          webSearch: agentWebSearch,
          generationMode,
          ...(selectedStyleRefs.length > 0 ? { styleRefs: [...selectedStyleRefs] } : {}),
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
      const setupHint = agentSetupHint(agentModel, curProvider);
      if (!importOnly && !bypassByok && setupHint) {
        setPendingByokAction(() => executeHomeSubmitRef.current(true));
        openSettingsModal(true, 'providers', undefined, agentModel);
        return;
      }

      setSubmitting(true);
      try {
        const { continuePromptIntoCanvas } = await import('@/lib/continueToCanvas');
        await continuePromptIntoCanvas({
          prompt: trimmed,
          importOnly,
          uploadedFiles: attachedFiles,
          attachedName: attachedFiles[0]?.name ?? null,
          modelId: agentModel,
          modelLabel: activeModelOption.displayLabel || activeModelOption.label,
          thinkingEffort: agentThinkingEffort,
          webSearch: agentWebSearch,
          generationMode,
          ...(selectedStyleRefs.length > 0 ? { styleRefs: [...selectedStyleRefs] } : {}),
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
    if (!isAuthenticated) {
      setPendingIntent({ type: 'enter_canvas' });
      setAuthMode('login');
      enterAuth('login');
      return;
    }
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

  const trimmedPrompt = prompt.trim();
  const willAppendExample = !!trimmedPrompt &&
    ![...starters, ...t.home.presets].some(p => p.prompt.trim() === trimmedPrompt);
  const handleSelectPreset = (presetPrompt: string) => {
    setHashMatch(null);
    if (trimmedPrompt === presetPrompt.trim()) {
      insertPrompt('');
      return;
    }
    const next = willAppendExample ? prompt.trimEnd() + '\n' + presetPrompt : presetPrompt;
    insertPrompt(next);
  };

  const renderPresetIcon = (presetId: string, active: boolean) => {
    const toneCls = active ? 'text-accent' : 'text-fg-muted group-hover/preset:text-fg';
    switch (presetId) {
      case 'image': return <ImageIcon className={`h-3.5 w-3.5 ${toneCls}`} />;
      case 'audio': return <Music className={`h-3.5 w-3.5 ${toneCls}`} />;
      case 'video':
      case 'storyboard':
        return <Clapperboard className={`h-3.5 w-3.5 shrink-0 ${toneCls}`} strokeWidth={1.75} />;
      case 'anime_comic':
        return <Film className={`h-3.5 w-3.5 shrink-0 ${toneCls}`} strokeWidth={1.75} />;
      case 'commercial':
        return <ShoppingBag className={`h-3.5 w-3.5 shrink-0 ${toneCls}`} strokeWidth={1.75} />;
      case 'clone_remake':
        return <Wand2 className={`h-3.5 w-3.5 shrink-0 ${toneCls}`} strokeWidth={1.75} />;
      case 'character':
        return <UserRound className={`h-3.5 w-3.5 shrink-0 ${toneCls}`} strokeWidth={1.75} />;
      default:
        return <Scissors className={`h-3.5 w-3.5 shrink-0 ${toneCls}`} strokeWidth={1.75} />;
    }
  };

  const focusedPlaceholder = copy('想创作什么？','想創作什麼？','What would you like to create?');
  const attachedPlaceholder = importDraft
    ? copy('仅导入素材','僅匯入素材','Import files only')
    : copy('想用这些素材做什么？','想用這些素材做什麼？','What would you like to make with these files?');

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
            <h1 className="text-[clamp(2.23rem,4.1vw,4.15rem)] leading-[1.23] text-balance font-semibold tracking-[-0.03em] text-fg">
              {t.home.headline}
            </h1>
          </div>

          {/* Two-Tier Solid-Panel Composer */}
          <div className="lm-home-enter-delay-1 relative z-30 mt-8 sm:mt-10 w-full max-w-[740px]">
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

            {resumeImport && <div className="mb-2 flex flex-wrap items-center gap-3 text-caption">
              <span role="status">{copy('已导入', '已匯入', 'Imported')} {savedCount}/{resumeImport.items.length}</span>
              {!resumeImport.sending && <button type="button" className="font-medium text-accent" disabled={submitting || !!missing.length}
                onClick={() => void executeHomeSubmit(false, resumeImport.importOnly)}>
                {resumeImport.importOnly
                  ? copy(`继续导入剩余 ${remaining} 项`, `繼續匯入剩餘 ${remaining} 項`, `Import remaining ${remaining}`)
                  : copy('继续导入并发送', '繼續匯入並傳送', 'Continue and send')}
              </button>}
              <button type="button" className="text-accent" disabled={submitting}
                onClick={() => void openCanvasInWorkspace(resumeImport.canvas)}>{copy('查看画布','查看畫布','View canvas')}</button>
              <button type="button" className="text-fg-muted" disabled={submitting}
                onClick={() => { forgetImport(); setResumeImport(null); }}>{copy('结束上次导入', '結束上次匯入', 'End previous import')}</button>
            </div>}
            {importDraft && (
              <div className="mb-2 flex flex-wrap gap-2 text-xs text-fg-muted">
                {copy('仅导入画布，不发送指令', '僅匯入畫布，不傳送指令', 'Import only. No prompt will be sent.')}
                <button type="button" className="text-accent" onClick={() => setImportDraft(false)}>
                  {copy('改为创作', '改為創作', 'Switch to creation')}
                </button>
              </div>
            )}
            {missing.length > 0 ? (
              <div role="alert" className="mb-2 break-words text-xs text-fg-muted">
                {copy('请重新添加附件', '請重新加入附件', 'Reattach files ')}「{missing.join('、')}」
                <button type="button" className="ml-2 text-accent" onClick={() => setMissing([])}>{copy('移除缺失引用', '移除遺失引用', 'Remove missing files')}</button>
              </div>
            ) : saved && !importDraft && hasHomeClearable ? (
              <p className="mb-2 text-xs text-fg-muted">{copy('已恢复草稿，尚未发送','已復原草稿，尚未傳送','Draft recovered. Nothing sent.')}</p>
            ) : null}
            <form
              onSubmit={(e) => void handleSubmit(e)}
              onClickCapture={e => keepRemovalFocus(e, () => promptInputRef.current?.focus())}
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
              className={`lm-home-editor relative z-30 w-full rounded-[24px] border bg-panel px-4 pt-5 pb-4 sm:px-5 transition-[border-color,box-shadow] cursor-text focus-within:border-accent ${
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
                    <div key={item.id} className="group/att relative flex max-w-full items-center gap-1.5">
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
                          className="relative block h-14 w-14 shrink-0 overflow-hidden rounded-[12px] border border-line bg-control shadow-2xs transition-all duration-150 hover:border-line-strong hover:shadow-lm-sm cursor-zoom-in"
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
                        data-remove
                        aria-label={copy('移除附件 ', '移除附件 ', 'Remove attachment ') + item.file.name}
                        className="lm-dismiss inline-flex size-[26px] shrink-0 cursor-pointer items-center justify-center rounded-full bg-control text-fg-muted hover:bg-hover hover:text-fg"
                      >
                        <X className="size-[14px]" aria-hidden="true" />
                      </button>
                    </div>
                  ))}
                </div>
              )}

              {/* Selected # Style / Format Pills + Inline StyleMentionMenu */}
              {isAuthenticated && hashMatch && (
                <div ref={styleMenuWrapRef} className="absolute top-[calc(100%+8px)] left-4 z-50">
                  <StyleMentionMenu
                    ref={styleMenuRef}
                    open={Boolean(hashMatch)}
                    query={hashMatch.query}
                    selectedStyleIds={selectedStyleRefs.map((s) => s.style_id)}
                    onSelect={handleSelectHomeStyleCard}
                    onDismiss={() => setHashMatch(null)}
                  />
                </div>
              )}

              {selectedStyleRefs.length > 0 && (
                <div
                  onClick={(e) => e.stopPropagation()}
                  className={`mb-2.5 flex flex-wrap items-center gap-1.5 cursor-default ${
                    hasHomeClearable ? 'pr-7' : ''
                  }`}
                >
                  {selectedStyleRefs.map((st) => {
                    const isFmt = st.kind === 'format';
                    return (
                      <span
                        key={st.style_id}
                        className={`inline-flex max-w-full items-center gap-1.5 rounded-full sm:max-w-[260px] border py-0.5 pr-1.5 pl-2 text-[11px] font-medium shadow-2xs ${
                          isFmt
                            ? 'border-info/30 bg-info/10 text-info'
                            : 'border-accent/30 bg-accent-soft text-accent'
                        }`}
                      >
                        {isFmt ? (
                          <Clapperboard className="h-3 w-3 shrink-0" strokeWidth={1.8} />
                        ) : (
                          <Palette className="h-3 w-3 shrink-0" strokeWidth={1.8} />
                        )}
                        <span className="truncate">#{st.title}</span>
                        {st.default_ratio && (
                          <span className="shrink-0 rounded-[4px] bg-black/6 dark:bg-white/10 px-1 py-0.2 font-mono text-[10px]">
                            {st.default_ratio}
                          </span>
                        )}
                        <button
                          type="button"
                          data-remove
                          aria-label={copy('移除风格参考 ', '移除風格參考 ', 'Remove style reference ') + st.title}
                          onClick={() =>
                            setSelectedStyleRefs((prev) =>
                              prev.filter((item) => item.style_id !== st.style_id),
                            )
                          }
                          className="lm-dismiss inline-flex size-[26px] shrink-0 cursor-pointer items-center justify-center rounded-full hover:bg-hover"
                        >
                          <X className="size-[14px]" aria-hidden="true" />
                        </button>
                      </span>
                    );
                  })}
                </div>
              )}

              {/* Multi-line Textarea + Typewriter Overlay */}
              <div className="group/tw relative w-full">
                {showExample && (
                  <div
                    className="pointer-events-none absolute inset-0 flex items-start justify-between gap-3 overflow-hidden pl-0.5 text-[max(16px,1.23rem)] leading-[1.55] text-fg-muted select-none"
                  >
                    <div aria-hidden="true" className="min-w-0 flex-1">
                      <span>{exampleText}</span>
                      {!reducedMotion && <span className="lm-typewriter-caret" />}
                    </div>
                    {exampleText.length >= 14 && (
                      <button
                        type="button"
                        tabIndex={-1}
                        onClick={adoptCurrentRotatingPrompt}
                        className="pointer-events-auto relative z-20 mt-0.5 hidden min-h-[24px] shrink-0 items-center gap-1 rounded-[6px] border border-line bg-panel/85 px-1.5 py-0.5 text-[11px] font-medium text-fg-muted pointer-coarse:min-h-[44px] opacity-0 shadow-2xs transition-all group-hover/tw:opacity-100 pointer-coarse:opacity-100 hover:border-line-strong hover:text-fg sm:inline-flex cursor-pointer"
                      >
                        <span className="rounded-[3px] border border-line bg-control px-1 font-mono text-[10px]">
                          Tab
                        </span>
                        <span>{locale === 'en' ? 'Try this' : locale === 'zh-TW' ? '填入範例' : '填入示例'}</span>
                      </button>
                    )}
                  </div>
                )}

                <textarea
                  data-home-prompt
                  ref={promptInputRef}
                  rows={2}
                  value={prompt}
                  onFocus={() => setIsInputFocused(true)}
                  onBlur={() => setIsInputFocused(false)}
                  onClick={(e) => {
                    if (!isAuthenticated) return;
                    const caret = e.currentTarget.selectionStart ?? prompt.length;
                    setHashMatch(detectHashStyleAtCursor(prompt, caret));
                  }}
                  onKeyUp={(e) => {
                    if (!isAuthenticated) return;
                    if (
                      e.key === 'ArrowLeft' ||
                      e.key === 'ArrowRight' ||
                      e.key === 'Home' ||
                      e.key === 'End'
                    ) {
                      const caret = e.currentTarget.selectionStart ?? prompt.length;
                      setHashMatch(detectHashStyleAtCursor(prompt, caret));
                    }
                  }}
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
                    if (isAuthenticated && hashMatch) {
                      if (styleMenuRef.current?.handleKeyDown(e)) {
                        e.stopPropagation();
                        return;
                      }
                    }
                    if (
                      e.key === 'Tab' &&
                      !e.shiftKey && !e.altKey && !e.metaKey && !e.ctrlKey &&
                      canSuggest && !hashMatch && currentExample
                    ) {
                      e.preventDefault();
                      adoptCurrentRotatingPrompt();
                      return;
                    }
                    if (e.key === 'Enter' && !e.shiftKey && !isComposing) {
                      e.preventDefault();
                      void executeHomeSubmit(false);
                    }
                  }}
                  onChange={(e) => {
                    const val = e.target.value;
                    const caret = e.target.selectionStart ?? val.length;
                    setPrompt(val);
                    if (isAuthenticated) {
                      setHashMatch(detectHashStyleAtCursor(val, caret));
                    }
                  }}
                  onCompositionStart={() => setIsComposing(true)}
                  onCompositionEnd={(e) => {
                    setIsComposing(false);
                    if (isAuthenticated) {
                      const val = e.currentTarget.value;
                      const caret = e.currentTarget.selectionStart ?? val.length;
                      setHashMatch(detectHashStyleAtCursor(val, caret));
                    }
                  }}
                  placeholder={
                    attachedFiles.length > 0 || selectedStyleRefs.length > 0 || missing.length > 0 || importDraft
                      ? attachedPlaceholder
                      : isInputFocused
                        ? focusedPlaceholder
                        : undefined
                  }
                  aria-label={t.home.inputAria}
                  className={`relative z-10 block max-h-[168px] min-h-[48px] w-full resize-none overflow-y-auto bg-transparent pl-0.5 pr-0 py-0 text-[max(16px,1.23rem)] leading-[1.55] text-fg outline-none placeholder:text-fg-muted ${
                    hasHomeClearable ? 'pr-7' : ''
                  }`}
                />
              </div>

              {/* Bottom Composer Toolbar */}
              <div className="lm-home-options relative mt-4 flex flex-wrap items-center gap-x-1.5 gap-y-1.5 cursor-default">
                {isAuthenticated ? (
                  <>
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
                      className={`lm-home-option flex h-7 w-7 items-center justify-center rounded-full border transition-colors cursor-pointer ${
                        plusOpen
                          ? 'border-line-strong bg-panel text-fg'
                          : 'border-line bg-control/70 text-fg-muted hover:border-line-strong hover:bg-panel hover:text-fg'
                      }`}
                    >
                      <Plus className="h-3.5 w-3.5 shrink-0" strokeWidth={1.75} aria-hidden="true" />
                    </button>
                  </div>
                  <button
                    type="button"
                      onClick={() => {
                        setPlusOpen(false);
                        setModelOpen(false);
                        setThinkingOpen(false);
                        setMediaTierOpen(false);
                        setGenModeOpen(false);
                        handleOpenHomeHashMenu();
                      }}
                      title={
                        locale === 'en'
                          ? 'Attach director aesthetics or media format card (#)'
                          : locale === 'zh-TW'
                            ? '掛載導演美學或媒介體裁卡 (#)'
                            : '挂载导演美学或媒介体裁卡 (#)'
                      }
                      className={`lm-home-option inline-flex h-7 items-center gap-1 rounded-full border px-2.5 text-[12px] font-medium whitespace-nowrap transition-colors cursor-pointer ${
                        selectedStyleRefs.length > 0 || Boolean(hashMatch)
                          ? 'border-accent/35 bg-accent-soft text-accent'
                          : 'border-line bg-control/70 text-fg-muted hover:border-line-strong hover:bg-panel hover:text-fg'
                      }`}
                    >
                      <Hash className="h-3.5 w-3.5 shrink-0" strokeWidth={1.75} aria-hidden="true" />
                      <span className="hidden sm:inline">
                        {locale === 'en' ? 'Style' : locale === 'zh-TW' ? '風格' : '风格'}
                      </span>
                    </button>
                  </>
                ) : (
                  <button
                    type="button"
                    onClick={() => homeUploadInputRef.current?.click()}
                    title={attachTooltip}
                    className="lm-home-option inline-flex h-7 items-center gap-1.5 rounded-full px-2.5 text-[12px] font-medium text-fg-muted transition-colors hover:bg-control/85 hover:text-fg cursor-pointer"
                  >
                    <Paperclip className="h-3.5 w-3.5 shrink-0" strokeWidth={1.75} aria-hidden="true" />
                    <span className="hidden sm:inline">{t.home.attachLabel}</span>
                  </button>
                )}

                <div className="contents">
                  {/* Agent Base Model Dropdown */}
                  <div ref={modelRef} className="lm-home-model relative ml-auto min-w-0 max-w-full">
                    <button
                      type="button"
                      aria-haspopup="listbox"
                      aria-expanded={modelOpen}
                      title={
                        locale === 'en'
                          ? `Base model: ${activeModelOption.displayLabel} (${activeModelOption.descEn})`
                          : locale === 'zh-TW'
                            ? `Agent 底座模型：${activeModelOption.displayLabel}（${activeModelOption.descTw}）`
                            : `Agent 底座模型：${activeModelOption.displayLabel}（${activeModelOption.desc}）`
                      }
                      onClick={() => {
                        setModelOpen((v) => !v);
                        setPlusOpen(false);
                        setThinkingOpen(false);
                        setMediaTierOpen(false);
                        setGenModeOpen(false);
                      }}
                      className="lm-home-option inline-flex h-7 items-center gap-1 rounded-full border border-line bg-control/70 px-3 text-[12px] font-medium whitespace-nowrap text-fg-muted transition-colors hover:border-line-strong hover:bg-panel hover:text-fg aria-expanded:border-line-strong aria-expanded:bg-panel aria-expanded:text-fg cursor-pointer"
                    >
                      <span className="truncate">{activeModelOption.displayLabel}</span>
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
                                {opt.displayLabel}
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
                      className="lm-home-option inline-flex h-7 items-center gap-1.5 rounded-full border border-line bg-control/70 px-3 text-[12px] font-medium whitespace-nowrap text-fg-muted transition-colors hover:border-line-strong hover:bg-panel hover:text-fg aria-expanded:border-line-strong aria-expanded:bg-panel aria-expanded:text-fg cursor-pointer"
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
                            ? `選模策略：${activeMediaTierOption.labelTw}（${activeMediaTierOption.descTw}）`
                            : `选模策略：${activeMediaTierOption.label}（${activeMediaTierOption.desc}）`
                      }
                      className={`lm-home-option inline-flex h-7 items-center gap-1.5 rounded-full border px-3 text-[12px] font-medium whitespace-nowrap transition-colors cursor-pointer ${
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
                            ? `選模 · ${activeMediaTierOption.shortLabelTw}`
                            : `选模 · ${activeMediaTierOption.shortLabel}`}
                      </span>
                    </button>

                    {mediaTierOpen && (
                      <div
                        role="listbox"
                        aria-label={
                          locale === 'en'
                            ? 'Media quality tier'
                            : locale === 'zh-TW'
                              ? '選模策略'
                              : '选模策略'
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
                          ? `New canvas generation · ${activeGenModeOption.labelEn} (${activeGenModeOption.descEn})`
                          : locale === 'zh-TW'
                            ? `新畫布生成方式：${activeGenModeOption.labelTw}（${activeGenModeOption.descTw}）`
                            : `新画布生成方式：${activeGenModeOption.label}（${activeGenModeOption.desc}）`
                      }
                      className={`lm-home-option inline-flex h-7 items-center gap-1.5 rounded-full border px-2.5 text-[12px] font-medium whitespace-nowrap transition-colors cursor-pointer ${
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
                              ? '新畫布生成方式'
                              : '新画布生成方式'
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
                    className={`lm-home-option inline-flex h-7 items-center gap-1.5 rounded-full border px-3 text-[12px] font-medium whitespace-nowrap transition-colors cursor-pointer ${
                      agentWebSearch
                        ? 'border-accent/35 bg-accent-soft text-accent'
                        : 'border-line bg-control/70 text-fg-muted hover:border-line-strong hover:bg-panel hover:text-fg'
                    }`}
                  >
                    <Globe className="h-3.5 w-3.5 shrink-0" strokeWidth={1.75} aria-hidden="true" />
                    <span className="hidden sm:inline">{t.home.smartSearch}</span>
                  </button>

                  {/* Send or import */}
                  <button
                    type="submit"
                    disabled={submitting}
                    aria-label={importDraft ? copy('仅导入画布','僅匯入畫布','Import only') : t.home.sendAria}
                    className="lm-home-send lm-press ml-auto inline-flex sm:ml-1 size-[38px] shrink-0 items-center justify-center rounded-full bg-cta text-cta-fg shadow-lm-cta transition-all hover:bg-cta-hover disabled:pointer-events-none disabled:opacity-45 cursor-pointer"
                  >
                    <ArrowUp className="h-4 w-4" strokeWidth={2} aria-hidden="true" />
                  </button>
                </div>
              </div>
            </form>

            {/* Media and additional starting points */}
            <div className="lm-home-starters relative z-10 mt-5 flex flex-wrap items-center justify-center gap-2">
              {(moreScenes ? [...starters, ...t.home.presets] : starters).map((preset) => {
                const isActivePreset = trimmedPrompt === preset.prompt.trim();
                return (
                  <button
                    key={preset.id}
                    type="button"
                    aria-pressed={isActivePreset}
                    onClick={() => handleSelectPreset(preset.prompt)}
                    className={`group/preset inline-flex min-h-[38px] items-center gap-2 rounded-full border px-3.5 text-body font-medium cursor-pointer ${
                      isActivePreset
                        ? 'border-accent bg-chosen text-accent font-semibold'
                        : 'border-line bg-panel text-fg hover:border-line-strong hover:bg-control'
                    }`}
                  >
                    {renderPresetIcon(preset.id, isActivePreset)}
                    <span>{willAppendExample
                      ? copy(`追加${preset.label}示例`, `追加${preset.label}範例`, `Append ${preset.label} example`)
                      : preset.label}</span>
                  </button>
                );
              })}
              <button type="button" className="inline-flex min-h-[38px] items-center gap-2 rounded-full border border-line bg-panel px-3.5 text-body font-medium hover:bg-control"
                onClick={() => homeUploadInputRef.current?.click()}><Paperclip className="h-3.5 w-3.5" />{copy('已有素材','已有素材','Use my files')}</button>
              <button type="button" aria-expanded={moreScenes} className="px-2 text-label text-fg-muted hover:text-fg" onClick={() => setMoreScenes(v => !v)}>
                {moreScenes ? copy('收起','收合','Less') : copy('更多场景','更多情境','More ideas')}
              </button>
            </div>
            {!importDraft && attachedFiles.length > 0 && (
              <div className="mt-4 flex justify-center">
                <button type="button" disabled={submitting} className="lm-action text-label font-medium text-accent"
                  onClick={() => void executeHomeSubmit(false, true)}>
                  {copy('仅导入画布','僅匯入畫布','Import only')}
                </button>
              </div>
            )}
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
                  {(!recentReady || recentCanvases.length > 0) && (
                    <Button
                      variant="ghost"
                      size="sm"
                      disabled={submitting}
                      icon={<Plus className="h-3.5 w-3.5" strokeWidth={1.75} />}
                      onClick={() => void handleNewProjectCard()}
                    >
                      {t.home.newProject}
                    </Button>
                  )}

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
                      <div className="mt-0.5 truncate text-caption text-fg-muted tabular-nums">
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
