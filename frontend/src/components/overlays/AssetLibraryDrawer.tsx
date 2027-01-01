import { useCopy } from '@/lib/localeText';
import { shortcut } from '@/lib/canvasShortcuts';
import { assetDescription, assetEntries } from '@/lib/mediaFacts';
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import {
  Bookmark,
  Check,
  CheckSquare,
  ChevronDown,
  ChevronUp,
  Copy,
  Download,
  FileText,
  Folder,
  FolderPlus,
  History,
  Image as ImageIcon,
  LayoutTemplate,
  Music,
  Palette,
  Pencil,
  Plus,
  Search,
  Sparkles,
  Trash2,
  Upload,
  Users,
  Video,
  X,
} from 'lucide-react';
import {
  batchDeleteAssetsApi,
  batchDeleteTemplatesApi,
  createAssetFolderApi,
  deleteAssetApi,
  deleteAssetFolderApi,
  deleteStyleCardApi,
  deleteTemplateApi,
  downloadBatchZipApi,
  duplicateAssetApi,
  fetchAssetFoldersApi,
  fetchAssetsApi,
  fetchStyleCardsApi,
  fetchTemplatesApi,
  updateAssetApi,
  updateTemplateApi,
  uploadAssetFile,
} from '@/api';
import { ConfirmDialogModal } from '@/components/common/ConfirmDialogModal';
import { MediaThumbPreview } from '@/components/common/MediaThumbPreview';
import { invalidateStyleMentionCache } from '@/store/styleMentionCache';
import {
  StyleCardEditorModal,
  type StyleCardEditorMode,
} from '@/components/overlays/StyleCardEditorModal';
import {
  Badge,
  Button,
  Chip,
  EmptyState,
  IconButton,
  SegmentedControl,
  Skeleton,
} from '@/components/ui';
import { useEscapeLayer } from '@/hooks/useEscapeLayer';
import { usePresence } from '@/hooks/usePresence';
import { LAYERS } from '@/lib/layers';
import { validateMediaUploadFile } from '@/lib/mediaTools';
import {
  hasActiveProductionBible,
  resolveProductionBibleSubtitle,
} from '@/lib/productionBible';
import { useAuthStore } from '@/store/useAuthStore';
import { useCanvasStore } from '@/store/useCanvasStore';
import { useRuntimeStore, type LibraryTab } from '@/store/useRuntimeStore';
import { useTeamStore } from '@/store/useTeamStore';
import type {
  AssetItem,
  NodeModality,
  ProductionBibleData,
  SpaceType,
  StyleCardCategory,
  StyleCardItem,
  WorkflowTemplateItem,
  WorkflowTemplateNodeSpec,
} from '@/types/canvas';

type TemplateScopeFilter = 'all' | 'mine' | 'team';

type StyleFilterChipId =
  | 'all'
  | 'mine_team'
  | StyleCardCategory;

const styleFilters = (copy: ReturnType<typeof useCopy>): { id: StyleFilterChipId; label: string }[] => [
  { id: 'all', label: copy('全部', '全部', 'All') },
  { id: 'mine_team', label: copy('我的/团队', '我的/團隊', 'My & team styles') },
  { id: 'media_format', label: copy('体裁媒介', '體裁媒介', 'Formats') },
  { id: 'cinema_auteur', label: copy('电影大师', '電影大師', 'Directors') },
  { id: 'film_genre', label: copy('影视纪实', '影視紀實', 'Film & documentary') },
  { id: 'animation_acg', label: copy('动漫潮玩', '動漫潮玩', 'Animation') },
  { id: 'short_drama_social', label: copy('微短剧', '微短劇', 'Short dramas') },
  { id: 'commercial_tvc', label: copy('商业广告', '商業廣告', 'Advertising') },
  { id: 'fine_art_editorial', label: copy('艺术插画', '藝術插畫', 'Illustration') },
];

const BIBLE_META_KEYS = new Set([
  'preset_style_id',
  'preset_format_id',
  'preset_managed_keys',
  'fallback_default_ratio',
  'updated_at',
]);

function isAbortError(err: unknown): boolean {
  if (!err) return false;
  if (err instanceof Error && err.name === 'AbortError') return true;
  return Boolean((err as { aborted?: boolean }).aborted);
}

function matchesStyleSearchKeyword(card: StyleCardItem, kw: string): boolean {
  if (!kw) return true;
  const fields = [
    card.title,
    card.summary_l0,
    card.category_label,
    card.category,
    card.bible_medium_anchor,
    card.optical_and_color,
    card.camera_and_staging,
    card.pacing_and_sound,
    card.safe_zones_and_specs,
    card.default_ratio ?? '',
  ];
  for (const f of fields) {
    if (f && f.toLowerCase().includes(kw)) return true;
  }
  if (card.aliases?.some((a) => a.toLowerCase().includes(kw))) return true;
  if (card.tags?.some((tg) => tg.toLowerCase().includes(kw))) return true;
  return false;
}

function buildProductionBibleFromStyleCard(
  card: StyleCardItem,
  prevBible?: ProductionBibleData | null,
  knownCardsMap?: ReadonlyMap<string, StyleCardItem>,
  opts?: { unset?: boolean },
): ProductionBibleData | null {
  const unset = Boolean(opts?.unset);
  const rawPrevManaged = new Set(
    Array.isArray(prevBible?.preset_managed_keys)
      ? prevBible.preset_managed_keys.filter(
          (k): k is string => typeof k === 'string' && Boolean(k.trim()),
        )
      : [],
  );
  const hasFallbackDefaultRatio = rawPrevManaged.has('fallback_default_ratio');
  const prevManaged = new Set(
    Array.from(rawPrevManaged).filter((k) => k !== 'fallback_default_ratio'),
  );
  const prevFormatId = prevBible?.preset_format_id?.trim() || undefined;
  const prevStyleId = prevBible?.preset_style_id?.trim() || undefined;

  // Clone all unmanaged custom/manual non-empty keys from prevBible
  const base: ProductionBibleData = {};
  if (prevBible && typeof prevBible === 'object') {
    for (const [k, v] of Object.entries(prevBible)) {
      if (BIBLE_META_KEYS.has(k) || prevManaged.has(k)) continue;
      if (k === 'default_ratio' && hasFallbackDefaultRatio) continue;
      if (v === undefined || v === null || v === '') continue;
      if (typeof v === 'string' && !v.trim()) continue;
      if (Array.isArray(v) && v.length === 0) continue;
      base[k] = v;
    }
  }

  let nextFormatId: string | undefined;
  let nextStyleId: string | undefined;
  if (card.kind === 'format') {
    nextFormatId = unset ? undefined : card.style_id;
    nextStyleId = prevStyleId === card.style_id ? undefined : prevStyleId;
  } else {
    nextStyleId = unset ? undefined : card.style_id;
    nextFormatId = prevFormatId === card.style_id ? undefined : prevFormatId;
  }
  if (unset) {
    if (nextFormatId === card.style_id) nextFormatId = undefined;
    if (nextStyleId === card.style_id) nextStyleId = undefined;
  }

  const resolveCard = (id?: string): StyleCardItem | undefined => {
    if (!id) return undefined;
    if (id === card.style_id) return card;
    return knownCardsMap?.get(id);
  };
  const formatCard = resolveCard(nextFormatId);
  const styleCard = resolveCard(nextStyleId);

  const getPrevManagedStr = (key: string): string | undefined => {
    if (!prevManaged.has(key) || !prevBible) return undefined;
    const raw = prevBible[key];
    return typeof raw === 'string' && raw.trim() ? raw.trim() : undefined;
  };
  const stripUnsetPacing = (mergedRaw?: string): string | undefined => {
    const trimmed = mergedRaw?.trim();
    if (!trimmed) return undefined;
    const rawTarget = card.pacing_and_sound?.trim();
    if (!unset || !rawTarget) return trimmed;

    const target220 = rawTarget.slice(0, 220).trim();
    const target240 = rawTarget.slice(0, 240).trim();

    if (trimmed === rawTarget || trimmed === target220 || trimmed === target240) {
      return undefined;
    }

    if (card.kind === 'format') {
      for (const cand of [rawTarget, target220]) {
        if (cand && trimmed.startsWith(`${cand}；`)) {
          const rest = trimmed.slice(cand.length + 1).trim();
          return rest ? rest.slice(0, 220) : undefined;
        }
      }
      if (
        rawTarget.length >= 239 &&
        trimmed.endsWith('；') &&
        rawTarget.startsWith(trimmed.slice(0, -1))
      ) {
        return undefined;
      }
      return trimmed;
    }

    for (const cand of [rawTarget, target220]) {
      if (cand && trimmed.endsWith(`；${cand}`)) {
        const rest = trimmed.slice(0, -(cand.length + 1)).trim();
        return rest ? rest.slice(0, 220) : undefined;
      }
    }
    if (trimmed.length >= 239 && trimmed.endsWith('；')) {
      const rest = trimmed.slice(0, -1).trim();
      return rest ? rest.slice(0, 220) : undefined;
    }
    let sepIdx = trimmed.indexOf('；');
    while (sepIdx !== -1) {
      const suffix = trimmed.slice(sepIdx + 1).trim();
      if (
        suffix &&
        (rawTarget.startsWith(suffix) || target220.startsWith(suffix)) &&
        sepIdx + 1 + rawTarget.length >= 240
      ) {
        const rest = trimmed.slice(0, sepIdx).trim();
        return rest ? rest.slice(0, 220) : undefined;
      }
      sepIdx = trimmed.indexOf('；', sepIdx + 1);
    }
    return trimmed;
  };

  const preset: Record<string, string> = {};
  const hasFormatAxis = Boolean(nextFormatId);
  const hasStyleAxis = Boolean(nextStyleId);

  const fmtRatio =
    formatCard?.default_ratio?.trim() ||
    (hasFormatAxis && !formatCard ? getPrevManagedStr('default_ratio') : undefined);
  const stlRatio =
    styleCard?.default_ratio?.trim() ||
    (hasStyleAxis && !styleCard
      ? (() => {
          const prevR = getPrevManagedStr('default_ratio');
          if (unset && card.kind === 'format' && card.default_ratio?.trim() === prevR) {
            return undefined;
          }
          return prevR;
        })()
      : undefined);
  const mergedRatio = fmtRatio || stlRatio;
  if (mergedRatio) preset.default_ratio = mergedRatio;

  const fmtSafeZones =
    formatCard?.safe_zones_and_specs?.trim().slice(0, 240) ||
    (hasFormatAxis && !formatCard ? getPrevManagedStr('safe_zones') : undefined);
  const stlSafeZones =
    styleCard?.safe_zones_and_specs?.trim().slice(0, 240) ||
    (hasStyleAxis && !styleCard
      ? (() => {
          const prevSz = getPrevManagedStr('safe_zones');
          if (
            unset &&
            card.kind === 'format' &&
            card.safe_zones_and_specs?.trim().slice(0, 240) === prevSz
          ) {
            return undefined;
          }
          return prevSz;
        })()
      : undefined);
  const mergedSafeZones = fmtSafeZones || stlSafeZones;
  if (mergedSafeZones) preset.safe_zones = mergedSafeZones;

  const stlVisual =
    styleCard?.bible_medium_anchor?.trim().slice(0, 80) ||
    (hasStyleAxis && !styleCard ? getPrevManagedStr('visual_style') : undefined);
  const fmtVisual =
    formatCard?.bible_medium_anchor?.trim().slice(0, 80) ||
    (hasFormatAxis && !formatCard && !hasStyleAxis
      ? (() => {
          const prevVs = getPrevManagedStr('visual_style');
          if (
            unset &&
            card.kind === 'style' &&
            card.bible_medium_anchor?.trim().slice(0, 80) === prevVs
          ) {
            return undefined;
          }
          return prevVs;
        })()
      : undefined);
  const mergedVisual = stlVisual || fmtVisual;
  if (mergedVisual) preset.visual_style = mergedVisual;

  const stlColor =
    styleCard?.optical_and_color?.trim().slice(0, 240) ||
    (hasStyleAxis && !styleCard ? getPrevManagedStr('color_palette') : undefined);
  const fmtColor =
    formatCard?.optical_and_color?.trim().slice(0, 240) ||
    (hasFormatAxis && !formatCard && !hasStyleAxis
      ? (() => {
          const prevCp = getPrevManagedStr('color_palette');
          if (prevCp) {
            if (
              unset &&
              card.kind === 'style' &&
              card.optical_and_color?.trim().slice(0, 240) === prevCp
            ) {
              return undefined;
            }
            return prevCp;
          }
          const prevLt = getPrevManagedStr('lighting');
          if (
            unset &&
            card.kind === 'style' &&
            card.optical_and_color?.trim().slice(0, 240) === prevLt
          ) {
            return undefined;
          }
          return prevLt;
        })()
      : undefined);
  const mergedColor = stlColor || fmtColor;
  if (mergedColor) preset.color_palette = mergedColor;

  const stlCamera =
    styleCard?.camera_and_staging?.trim().slice(0, 240) ||
    (hasStyleAxis && !styleCard ? getPrevManagedStr('camera_language') : undefined);
  const fmtCamera =
    formatCard?.camera_and_staging?.trim().slice(0, 240) ||
    (hasFormatAxis && !formatCard && !hasStyleAxis
      ? (() => {
          const prevCam = getPrevManagedStr('camera_language');
          if (
            unset &&
            card.kind === 'style' &&
            card.camera_and_staging?.trim().slice(0, 240) === prevCam
          ) {
            return undefined;
          }
          return prevCam;
        })()
      : undefined);
  const mergedCamera = stlCamera || fmtCamera;
  if (mergedCamera) preset.camera_language = mergedCamera;

  const fmtPacing =
    formatCard?.pacing_and_sound?.trim() ||
    (hasFormatAxis && !formatCard && (!prevStyleId || unset)
      ? stripUnsetPacing(getPrevManagedStr('audio_pacing'))
      : undefined);
  const stlPacing =
    styleCard?.pacing_and_sound?.trim() ||
    (hasStyleAxis && !styleCard && (!prevFormatId || unset)
      ? stripUnsetPacing(getPrevManagedStr('audio_pacing'))
      : undefined);
  if (fmtPacing && stlPacing) {
    preset.audio_pacing = `${fmtPacing}；${stlPacing}`.slice(0, 240);
  } else if (fmtPacing || stlPacing) {
    preset.audio_pacing = (fmtPacing || stlPacing)!.slice(0, 220);
  } else if ((hasFormatAxis && !formatCard) || (hasStyleAxis && !styleCard)) {
    const fallbackAp = stripUnsetPacing(getPrevManagedStr('audio_pacing'));
    if (fallbackAp) {
      preset.audio_pacing = fallbackAp.slice(0, hasFormatAxis && hasStyleAxis ? 240 : 220);
    }
  }

  const primaryAxisKeys = !unset
    ? new Set(
        card.kind === 'format'
          ? ['default_ratio', 'safe_zones']
          : ['visual_style', 'color_palette', 'camera_language'],
      )
    : null;

  const next: ProductionBibleData = { ...base };
  const managedKeys: string[] = [];
  for (const [pk, pv] of Object.entries(preset)) {
    if (!pv) continue;
    const lockedInBase = pk in base && !primaryAxisKeys?.has(pk);
    if (!lockedInBase) {
      next[pk] = pv;
      managedKeys.push(pk);
    }
  }

  if (nextStyleId) next.preset_style_id = nextStyleId;
  if (nextFormatId) next.preset_format_id = nextFormatId;
  if (managedKeys.length > 0) {
    next.preset_managed_keys = managedKeys;
  }

  if (!hasActiveProductionBible(next)) {
    return null;
  }

  next.updated_at = new Date().toISOString();
  return next;
}

type PendingLibraryAction =
  | {
      kind:
        | 'template'
        | 'asset'
        | 'history_item'
        | 'asset_folder'
        | 'move_asset_team'
        | 'style_card';
      id: string;
      name: string;
    }
  | {
      kind: 'batch_assets' | 'batch_history' | 'batch_templates';
      ids: string[];
    };

const MODALITY_SHORT: Record<NodeModality, string> = {
  image: '图',
  video: '视频',
  text: '文本',
  audio: '音频',
};

const MODALITY_ASSET_ICON: Record<string, typeof ImageIcon> = {
  image: ImageIcon,
  video: Video,
  audio: Music,
  text: FileText,
};

const GROUP_DOT_COLOR: Record<string, string> = {
  blue: 'var(--lm-mod-text)',
  emerald: 'var(--lm-mod-audio)',
  amber: 'var(--lm-accent)',
  rose: 'var(--lm-mod-image)',
  violet: 'var(--lm-mod-video)',
};

function summarizeTemplateModalities(nodes?: WorkflowTemplateNodeSpec[]): string {
  if (!nodes || nodes.length === 0) return '';
  const counts: Record<NodeModality, number> = {
    image: 0,
    video: 0,
    text: 0,
    audio: 0,
  };
  for (const nd of nodes) {
    if (nd.node_type in counts) {
      counts[nd.node_type] += 1;
    }
  }
  const order: NodeModality[] = ['image', 'video', 'text', 'audio'];
  return order
    .filter((m) => counts[m] > 0)
    .map((m) => `${counts[m]} ${MODALITY_SHORT[m]}`)
    .join(' · ');
}

function parseTemplateTagsInput(raw: string): string[] {
  const tokens = raw
    .split(/[,，、;；\n]+/)
    .map((s) => s.replace(/\s+/g, ' ').trim().slice(0, 24))
    .filter(Boolean);
  const seen = new Set<string>();
  const out: string[] = [];
  for (const tok of tokens) {
    const key = tok.toLowerCase();
    if (seen.has(key)) continue;
    seen.add(key);
    out.push(tok);
    if (out.length >= 12) break;
  }
  return out;
}

export function AssetLibraryDrawer({
  getViewportCenter,
}: {
  getViewportCenter: () => { x: number; y: number };
}) {
  const copy = useCopy();
  const insertLabel = copy('插入画布', '插入畫布', 'Insert into canvas');
  const readOnlyLabel = copy('插入画布需要编辑权限', '插入畫布需要編輯權限', 'Edit access required to insert');
  const assetDrawerOpen = useRuntimeStore((s) => s.assetDrawerOpen);
  const setAssetDrawerOpen = useRuntimeStore((s) => s.setAssetDrawerOpen);
  const sidebarCollapsed = useRuntimeStore((s) => s.sidebarCollapsed);
  const sidebarWidth = useRuntimeStore((s) => s.sidebarWidth);
  const activeTab = useRuntimeStore((s) => s.libraryTab);
  const libraryRefreshTicks = useRuntimeStore((s) => s.libraryRefreshTicks);
  const openLibraryDrawer = useRuntimeStore((s) => s.openLibraryDrawer);
  const setComposerBanner = useRuntimeStore((s) => s.setComposerBanner);
  const showToast = useRuntimeStore((s) => s.showToast);
  const composerStyleRefs = useRuntimeStore((s) => s.composerStyleRefs);
  const attachComposerStyleRef = useRuntimeStore((s) => s.attachComposerStyleRef);
  const removeComposerStyleRef = useRuntimeStore((s) => s.removeComposerStyleRef);

  const activeCanvasId = useCanvasStore((s) => s.activeCanvasId);
  const activeSpaceType = useCanvasStore((s) => s.activeSpaceType);
  const activeCanvasTeamId = useCanvasStore(
    (s) => s.canvases.find((c) => c.id === s.activeCanvasId)?.team_id ?? null,
  );
  const canEditActiveCanvas = useCanvasStore((s) => s.canEditActiveCanvas);
  const productionBible = useCanvasStore((s) => s.canvasSettings?.production_bible);
  const updateCanvasSettings = useCanvasStore((s) => s.updateCanvasSettings);
  const insertAssets = useCanvasStore((s) => s.insertAssets);
  const applyWorkflowTemplate = useCanvasStore((s) => s.applyWorkflowTemplate);

  const isAuthenticated = useAuthStore((s) => Boolean(s.token && s.user));
  const currentUserId = useAuthStore((s) => s.user?.id ?? null);
  const activeTeamId = useTeamStore((s) => s.activeTeamId);
  const teams = useTeamStore((s) => s.teams);
  const loadTeams = useTeamStore((s) => s.loadTeams);
  const effectiveTeamId = useMemo(() => {
    const isValidTeam = (tid?: string | null): tid is string =>
      Boolean(tid && (teams.length === 0 || teams.some((t) => t.id === tid)));
    if (activeSpaceType === 'team' && isValidTeam(activeCanvasTeamId)) {
      return activeCanvasTeamId;
    }
    if (isValidTeam(activeTeamId)) {
      return activeTeamId;
    }
    return teams.find((t) => t.is_default)?.id || teams[0]?.id || '';
  }, [activeSpaceType, activeCanvasTeamId, activeTeamId, teams]);

  const [spaceScope, setSpaceScope] = useState<SpaceType>('personal');
  const [mediaFilter, setMediaFilter] = useState<string>('');
  const [searchKw, setSearchKw] = useState('');
  const [committedSearchKw, setCommittedSearchKw] = useState('');
  const [knownStylesVersion, setKnownStylesVersion] = useState(0);
  const [showStyleChipsRightFade, setShowStyleChipsRightFade] = useState(true);
  const [folders, setFolders] = useState<string[]>([]);
  const [activeFolder, setActiveFolder] = useState<string | null>(null);
  const [newFolderName, setNewFolderName] = useState('');
  const [addingFolder, setAddingFolder] = useState(false);

  // Assets, History, Templates & Styles state
  const [assets, setAssets] = useState<AssetItem[]>([]);
  const [historyProjectScope, setHistoryProjectScope] = useState<'current' | 'all'>('all');
  const [templates, setTemplates] = useState<WorkflowTemplateItem[]>([]);
  const [templateScope, setTemplateScope] = useState<TemplateScopeFilter>('all');
  const [styleCards, setStyleCards] = useState<StyleCardItem[]>([]);
  const [styleFilter, setStyleFilter] = useState<StyleFilterChipId>('all');
  const [expandedStyleIds, setExpandedStyleIds] = useState<Record<string, boolean>>({});
  const [updatingBible, setUpdatingBible] = useState(false);
  const [styleEditorState, setStyleEditorState] = useState<{
    open: boolean;
    mode: StyleCardEditorMode;
    card: StyleCardItem | null;
  }>({ open: false, mode: 'create', card: null });

  // Unified Multi-Select & Batch Action state across all 3 tabs
  const [multiSelectMode, setMultiSelectMode] = useState(false);
  const [selectedAssetIds, setSelectedAssetIds] = useState<string[]>([]);
  const [selectedTemplateIds, setSelectedTemplateIds] = useState<string[]>([]);
  const [batchDeleting, setBatchDeleting] = useState(false);

  const [loading, setLoading] = useState(false);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [pendingLibraryAction, setPendingLibraryAction] = useState<PendingLibraryAction | null>(
    null,
  );
  const [editingTemplateId, setEditingTemplateId] = useState<string | null>(null);
  const [editTemplateName, setEditTemplateName] = useState('');
  const [editTemplateDesc, setEditTemplateDesc] = useState('');
  const [editTemplateTags, setEditTemplateTags] = useState('');
  const [savingTemplateEdit, setSavingTemplateEdit] = useState(false);
  const drawerRef = useRef<HTMLDivElement | null>(null);
  const styleChipsScrollRef = useRef<HTMLDivElement | null>(null);
  const isImeComposingRef = useRef(false);
  const [composing, setCompositionActive] = useState(false);
  const setComposing = useCallback((active: boolean) => {
    isImeComposingRef.current = active;
    setCompositionActive(active);
  }, []);
  const newFolderWrapRef = useRef<HTMLDivElement | null>(null);
  const creatingFolderRef = useRef(false);
  const returnToNewFolder = useRef(false);
  const finishFolderEntry = () => {
    returnToNewFolder.current = !!newFolderWrapRef.current?.contains(document.activeElement);
    setAddingFolder(false);
    setNewFolderName('');
  };
  useLayoutEffect(() => {
    if (!addingFolder && returnToNewFolder.current) {
      returnToNewFolder.current = false;
      if (assetDrawerOpen) drawerRef.current?.querySelector<HTMLElement>('[data-new-folder]')?.focus();
    }
  }, [addingFolder, assetDrawerOpen]);
  const uploadInputRef = useRef<HTMLInputElement | null>(null);
  const reloadSeqRef = useRef(0);
  const reloadAbortRef = useRef<AbortController | null>(null);
  const knownStyleCardsRef = useRef<Map<string, StyleCardItem>>(new Map());
  const warmedStyleScopeRef = useRef('');
  const updatingBibleRef = useRef(false);
  const prevTabRef = useRef<LibraryTab>(activeTab);
  const submittedSearchKwRef = useRef('');
  const lastAssetsTickRef = useRef(libraryRefreshTicks.assets);
  const lastTemplatesTickRef = useRef(libraryRefreshTicks.templates);
  const lastStylesTickRef = useRef(libraryRefreshTicks.styles);
  const styleWarmScopeKey = useMemo(
    () =>
      `${currentUserId ?? ''}:${teams
        .map((t) => t.id)
        .sort()
        .join(',')}:${libraryRefreshTicks.styles}`,
    [currentUserId, teams, libraryRefreshTicks.styles],
  );

  useEscapeLayer(
    assetDrawerOpen,
    () => {
      if (editingTemplateId) {
        if (!savingTemplateEdit) {
          setEditingTemplateId(null);
          setEditTemplateName('');
          setEditTemplateDesc('');
          setEditTemplateTags('');
        }
        return true;
      }
      if (addingFolder) {
        finishFolderEntry();
        return true;
      }
      if (multiSelectMode) {
        setMultiSelectMode(false);
        setSelectedAssetIds([]);
        setSelectedTemplateIds([]);
        return true;
      }
      setAssetDrawerOpen(false);
      return true;
    },
    LAYERS.DOCK_DRAWER,
  );

  useEffect(() => {
    if (!assetDrawerOpen) {
      setAddingFolder(false);
      setNewFolderName('');
      setEditingTemplateId(null);
      setEditTemplateName('');
      setEditTemplateDesc('');
      setEditTemplateTags('');
      setPendingLibraryAction(null);
      setMultiSelectMode(false);
      setSelectedAssetIds([]);
      setSelectedTemplateIds([]);
      setStyleEditorState({ open: false, mode: 'create', card: null });
      setComposing(false);
      setSearchKw('');
      setCommittedSearchKw('');
      submittedSearchKwRef.current = '';
      return;
    }
    const onDown = (e: PointerEvent) => {
      const target = e.target as HTMLElement | null;
      if (
        drawerRef.current &&
        target &&
        !drawerRef.current.contains(target) &&
        !target.closest('aside') &&
        !target.closest('[data-confirm-dialog="true"]') &&
        !target.closest('[aria-modal="true"]') &&
        !target.closest('[role="status"]') &&
        !target.closest('[data-creation-rail="true"]') &&
        !target.closest('[data-library-trigger="true"]')
      ) {
        openLibraryDrawer(false);
      }
    };
    window.addEventListener('pointerdown', onDown, true);
    return () => {
      window.removeEventListener('pointerdown', onDown, true);
    };
  }, [assetDrawerOpen, openLibraryDrawer]);

  useEffect(() => {
    if (!addingFolder) return;
    const onOutsideNewFolder = (e: PointerEvent) => {
      if (creatingFolderRef.current) return;
      const target = e.target as Node | null;
      if (newFolderWrapRef.current && target && !newFolderWrapRef.current.contains(target)) {
        setAddingFolder(false);
        setNewFolderName('');
      }
    };
    window.addEventListener('pointerdown', onOutsideNewFolder, true);
    return () => window.removeEventListener('pointerdown', onOutsideNewFolder, true);
  }, [addingFolder]);

  useEffect(() => {
    if (!assetDrawerOpen || !isAuthenticated || teams.length > 0) return;
    void loadTeams().catch((err) => {
      if (isAbortError(err)) return;
      useRuntimeStore
        .getState()
        .showToast(err instanceof Error ? err.message : '加载团队列表失败', 'warning');
    });
  }, [assetDrawerOpen, isAuthenticated, teams.length, loadTeams]);

  const updateStyleChipsRightFade = useCallback(() => {
    const el = styleChipsScrollRef.current;
    if (!el) return;
    setShowStyleChipsRightFade(el.scrollWidth - el.scrollLeft - el.clientWidth > 2);
  }, []);

  useEffect(() => {
    if (!assetDrawerOpen || activeTab !== 'styles') return;
    const rafId = window.requestAnimationFrame(() => {
      updateStyleChipsRightFade();
    });
    const el = styleChipsScrollRef.current;
    if (!el || typeof ResizeObserver === 'undefined') {
      return () => window.cancelAnimationFrame(rafId);
    }
    const ro = new ResizeObserver(() => updateStyleChipsRightFade());
    ro.observe(el);
    return () => {
      window.cancelAnimationFrame(rafId);
      ro.disconnect();
    };
  }, [assetDrawerOpen, activeTab, updateStyleChipsRightFade]);

  const reloadCurrentTab = async (overrideQuery?: string, opts?: { silent?: boolean }) => {
    reloadAbortRef.current?.abort();
    const ctrl = new AbortController();
    reloadAbortRef.current = ctrl;
    const reqSeq = ++reloadSeqRef.current;
    const silent = Boolean(opts?.silent);
    const effectiveKw = (
      overrideQuery !== undefined ? overrideQuery : submittedSearchKwRef.current
    ).trim();
    const tab = activeTab;
    const scope = spaceScope;
    const filter = mediaFilter;
    const folder = activeFolder;
    const histScope = historyProjectScope;
    const tplScope = templateScope;
    const teamId = effectiveTeamId;
    const canvasId = activeCanvasId;

    if (!silent) {
      setLoading(true);
      setLoadError(null);
    }
    try {
      if (tab === 'assets') {
        const scopedTeamId = scope === 'team' ? teamId || null : null;
        const [flds, list] = await Promise.all([
          fetchAssetFoldersApi(scope, scopedTeamId, ctrl.signal),
          fetchAssetsApi({
            mediaType: filter || undefined,
            spaceType: scope,
            teamId: scopedTeamId,
            folder,
            signal: ctrl.signal,
            savedOnly: true,
            q: effectiveKw || undefined,
          }),
        ]);
        if (ctrl.signal.aborted || reqSeq !== reloadSeqRef.current) return;
        const validIds = new Set(list.map((a) => a.id));
        setFolders(flds);
        setAssets(list);
        setLoadError(null);
        setSelectedAssetIds((prev) => {
          const next = prev.filter((id) => validIds.has(id));
          return next.length === prev.length ? prev : next;
        });
        if (folder !== null && !flds.includes(folder)) {
          setActiveFolder(null);
        }
        setPendingLibraryAction((prev) => {
          if (!prev) return null;
          if (prev.kind === 'asset' || prev.kind === 'move_asset_team') {
            return validIds.has(prev.id) ? prev : null;
          }
          if (prev.kind === 'asset_folder') {
            return flds.includes(prev.id) ? prev : null;
          }
          if (prev.kind === 'batch_assets') {
            const remaining = prev.ids.filter((id) => validIds.has(id));
            return remaining.length > 0
              ? remaining.length === prev.ids.length
                ? prev
                : { ...prev, ids: remaining }
              : null;
          }
          return prev;
        });
      } else if (tab === 'history') {
        const list = await fetchAssetsApi({
          mediaType: filter || undefined,
          canvasId: histScope === 'current' ? canvasId : undefined,
          signal: ctrl.signal,
          savedOnly: false,
          q: effectiveKw || undefined,
        });
        if (ctrl.signal.aborted || reqSeq !== reloadSeqRef.current) return;
        const validIds = new Set(list.map((a) => a.id));
        setAssets(list);
        setLoadError(null);
        setSelectedAssetIds((prev) => {
          const next = prev.filter((id) => validIds.has(id));
          return next.length === prev.length ? prev : next;
        });
        setPendingLibraryAction((prev) => {
          if (!prev) return null;
          if (prev.kind === 'history_item') {
            return validIds.has(prev.id) ? prev : null;
          }
          if (prev.kind === 'batch_history') {
            const remaining = prev.ids.filter((id) => validIds.has(id));
            return remaining.length > 0
              ? remaining.length === prev.ids.length
                ? prev
                : { ...prev, ids: remaining }
              : null;
          }
          return prev;
        });
      } else if (tab === 'templates') {
        const list = await fetchTemplatesApi(tplScope, teamId || null);
        if (ctrl.signal.aborted || reqSeq !== reloadSeqRef.current) return;
        const validIds = new Set(list.map((t) => t.id));
        setTemplates(list);
        setLoadError(null);
        setSelectedTemplateIds((prev) => {
          const next = prev.filter((id) => validIds.has(id));
          return next.length === prev.length ? prev : next;
        });
        setEditingTemplateId((cur) => (cur && !validIds.has(cur) ? null : cur));
        setPendingLibraryAction((prev) => {
          if (!prev) return null;
          if (prev.kind === 'template') {
            return validIds.has(prev.id) ? prev : null;
          }
          if (prev.kind === 'batch_templates') {
            const remaining = prev.ids.filter((id) => validIds.has(id));
            return remaining.length > 0
              ? remaining.length === prev.ids.length
                ? prev
                : { ...prev, ids: remaining }
              : null;
          }
          return prev;
        });
      } else if (tab === 'styles') {
        const categoryParam =
          styleFilter !== 'all' && styleFilter !== 'mine_team' ? styleFilter : undefined;
        const res = await fetchStyleCardsApi({
          scope: 'all',
          category: categoryParam,
          q: effectiveKw || undefined,
          signal: ctrl.signal,
        });
        for (const it of res.items) {
          knownStyleCardsRef.current.set(it.style_id, it);
        }
        if (!categoryParam && !effectiveKw) {
          warmedStyleScopeRef.current = styleWarmScopeKey;
        }
        if (ctrl.signal.aborted || reqSeq !== reloadSeqRef.current) return;
        setKnownStylesVersion((v) => v + 1);
        const list =
          styleFilter === 'mine_team'
            ? res.items.filter((it) => it.space_type !== 'official')
            : res.items;
        const validIds = new Set(list.map((c) => c.style_id));
        setStyleCards(list);
        setLoadError(null);
        setPendingLibraryAction((prev) => {
          if (!prev) return null;
          if (prev.kind === 'style_card') {
            return validIds.has(prev.id) ? prev : null;
          }
          return prev;
        });
      }
    } catch (err) {
      if (
        ctrl.signal.aborted ||
        isAbortError(err) ||
        reqSeq !== reloadSeqRef.current
      ) {
        return;
      }
      if (!silent) {
        const msg = err instanceof Error ? err.message : '加载列表失败，请重试';
        setLoadError(msg);
        showToast(msg, 'warning');
      }
    } finally {
      if (reloadAbortRef.current === ctrl) {
        reloadAbortRef.current = null;
      }
      if (!ctrl.signal.aborted && reqSeq === reloadSeqRef.current) {
        setLoading(false);
      }
    }
  };

  const reloadCurrentTabRef = useRef(reloadCurrentTab);
  reloadCurrentTabRef.current = reloadCurrentTab;

  // Reset cross-tab search state BEFORE reloadCurrentTab effect whenever activeTab changes from ANY caller
  useEffect(() => {
    if (prevTabRef.current !== activeTab) {
      prevTabRef.current = activeTab;
      setComposing(false);
      setSearchKw('');
      setCommittedSearchKw('');
      submittedSearchKwRef.current = '';
    }
  }, [activeTab]);

  useEffect(() => {
    if (!assetDrawerOpen) {
      reloadSeqRef.current += 1;
      reloadAbortRef.current?.abort();
      reloadAbortRef.current = null;
      setLoading(false);
      setLoadError(null);
      return;
    }
    setSelectedAssetIds([]);
    setSelectedTemplateIds([]);
    void reloadCurrentTab();
    return () => {
      reloadSeqRef.current += 1;
      reloadAbortRef.current?.abort();
      reloadAbortRef.current = null;
    };
  }, [
    assetDrawerOpen,
    activeTab,
    spaceScope,
    mediaFilter,
    activeFolder,
    historyProjectScope,
    templateScope,
    styleFilter,
    effectiveTeamId,
    activeCanvasId,
  ]);

  useEffect(() => {
    // Templates are filtered locally. Never send incomplete IME input to the server.
    if (!assetDrawerOpen || activeTab === 'templates' || composing) return;
    const nextKw = committedSearchKw.trim();
    if (nextKw === submittedSearchKwRef.current) return;
    const silent = activeTab === 'styles' &&
      (styleCards.length > 0 || knownStyleCardsRef.current.size > 0);
    const timer = window.setTimeout(() => {
      // Enter and the clear button submit immediately, superseding this timer.
      if (isImeComposingRef.current || nextKw === submittedSearchKwRef.current) return;
      submittedSearchKwRef.current = nextKw;
      void reloadCurrentTabRef.current(nextKw, { silent });
    }, 180);
    return () => window.clearTimeout(timer);
  }, [committedSearchKw, assetDrawerOpen, activeTab, composing, styleCards.length]);

  const activePresetStyleId = productionBible?.preset_style_id?.trim() || '';
  const activePresetFormatId = productionBible?.preset_format_id?.trim() || '';

  useEffect(() => {
    if (!assetDrawerOpen || activeTab !== 'styles' || !isAuthenticated) return;
    const missingStyle =
      Boolean(activePresetStyleId) && !knownStyleCardsRef.current.has(activePresetStyleId);
    const missingFormat =
      Boolean(activePresetFormatId) && !knownStyleCardsRef.current.has(activePresetFormatId);
    if (!missingStyle && !missingFormat) return;
    if (warmedStyleScopeRef.current === styleWarmScopeKey) return;
    const isUnfilteredReloadActive =
      (styleFilter === 'all' || styleFilter === 'mine_team') &&
      !searchKw.trim() &&
      !submittedSearchKwRef.current.trim();
    if (isUnfilteredReloadActive) return;

    const warmCtrl = new AbortController();
    void fetchStyleCardsApi({ scope: 'all', signal: warmCtrl.signal })
      .then((res) => {
        for (const it of res.items) {
          knownStyleCardsRef.current.set(it.style_id, it);
        }
        if (!warmCtrl.signal.aborted) {
          warmedStyleScopeRef.current = styleWarmScopeKey;
          setKnownStylesVersion((v) => v + 1);
        }
      })
      .catch(() => {});
    return () => {
      warmCtrl.abort();
    };
  }, [
    assetDrawerOpen,
    activeTab,
    isAuthenticated,
    activePresetStyleId,
    activePresetFormatId,
    styleFilter,
    searchKw,
    styleWarmScopeKey,
  ]);

  useEffect(() => {
    if (libraryRefreshTicks.assets === lastAssetsTickRef.current) return;
    lastAssetsTickRef.current = libraryRefreshTicks.assets;
    if (!assetDrawerOpen || (activeTab !== 'assets' && activeTab !== 'history')) return;
    void reloadCurrentTabRef.current(submittedSearchKwRef.current, { silent: true });
  }, [libraryRefreshTicks.assets, assetDrawerOpen, activeTab]);

  useEffect(() => {
    if (libraryRefreshTicks.templates === lastTemplatesTickRef.current) return;
    lastTemplatesTickRef.current = libraryRefreshTicks.templates;
    if (!assetDrawerOpen || activeTab !== 'templates') return;
    void reloadCurrentTabRef.current(submittedSearchKwRef.current, { silent: true });
  }, [libraryRefreshTicks.templates, assetDrawerOpen, activeTab]);

  useEffect(() => {
    if (libraryRefreshTicks.styles === lastStylesTickRef.current) return;
    lastStylesTickRef.current = libraryRefreshTicks.styles;
    if (!assetDrawerOpen || activeTab !== 'styles') return;
    void reloadCurrentTabRef.current(submittedSearchKwRef.current, { silent: true });
  }, [libraryRefreshTicks.styles, assetDrawerOpen, activeTab]);

  const displayedStyleCards = useMemo(() => {
    const kw = committedSearchKw.trim().toLowerCase();
    const shouldMergeKnown =
      Boolean(kw) || Boolean(submittedSearchKwRef.current.trim());
    let pool: StyleCardItem[];
    if (!shouldMergeKnown) {
      pool = styleCards;
    } else {
      const seen = new Set<string>();
      pool = [];
      for (const item of styleCards) {
        seen.add(item.style_id);
        pool.push(item);
      }
      for (const item of knownStyleCardsRef.current.values()) {
        if (!seen.has(item.style_id)) {
          seen.add(item.style_id);
          pool.push(item);
        }
      }
    }
    return pool.filter((card) => {
      if (styleFilter === 'mine_team' && card.space_type === 'official') {
        return false;
      }
      if (
        styleFilter !== 'all' &&
        styleFilter !== 'mine_team' &&
        card.category !== styleFilter
      ) {
        return false;
      }
      return matchesStyleSearchKeyword(card, kw);
    });
  }, [committedSearchKw, styleCards, styleFilter, knownStylesVersion]);

  const filteredTemplates = useMemo(() => {
    const kw = committedSearchKw.trim().toLowerCase();
    if (!kw) return templates;
    return templates.filter((tpl) => {
      if (tpl.name.toLowerCase().includes(kw)) return true;
      if ((tpl.description || '').toLowerCase().includes(kw)) return true;
      if ((tpl.tags ?? []).some((tg) => tg.toLowerCase().includes(kw))) return true;
      return (tpl.graph_data?.nodes ?? []).some(
        (n) =>
          (n.title || '').toLowerCase().includes(kw) ||
          (n.prompt || '').toLowerCase().includes(kw),
      );
    });
  }, [committedSearchKw, templates]);

  const isTemplateDeletable = (tpl: WorkflowTemplateItem): boolean =>
    tpl.space_type !== 'public' &&
    Boolean(tpl.user_id && currentUserId && tpl.user_id === currentUserId);

  const aliasCounts = useMemo(() => assetEntries(assets), [assets]);
  const selectableAssetIds = useMemo(() => assets.map((a) => a.id), [assets]);

  const selectableTemplateIds = useMemo(
    () => filteredTemplates.filter(isTemplateDeletable).map((t) => t.id),
    [filteredTemplates, currentUserId],
  );

  const deletableSelectedAssetIds = useMemo(() => {
    const deletableSet = new Set(assets.filter((a) => a.can_delete !== false).map((a) => a.id));
    return selectedAssetIds.filter((id) => deletableSet.has(id));
  }, [assets, selectedAssetIds]);

  const activeSelectableIds =
    activeTab === 'templates' ? selectableTemplateIds : selectableAssetIds;
  const activeSelectedIds =
    activeTab === 'templates' ? selectedTemplateIds : selectedAssetIds;
  const allCurrentSelected =
    activeSelectableIds.length > 0 &&
    activeSelectableIds.every((id) => activeSelectedIds.includes(id));

  const toggleMultiSelectMode = () => {
    setMultiSelectMode((v) => !v);
    setSelectedAssetIds([]);
    setSelectedTemplateIds([]);
    setEditingTemplateId(null);
    setEditTemplateName('');
    setEditTemplateDesc('');
    setEditTemplateTags('');
  };

  const handleToggleSelectAll = () => {
    if (activeTab === 'templates') {
      if (allCurrentSelected) {
        setSelectedTemplateIds([]);
      } else {
        setSelectedTemplateIds(selectableTemplateIds);
      }
    } else {
      if (allCurrentSelected) {
        setSelectedAssetIds([]);
      } else {
        setSelectedAssetIds(selectableAssetIds);
      }
    }
  };

  const drawerPresence = usePresence(assetDrawerOpen, 200);
  const returnFocus = useRef<HTMLElement | null>(null);
  useLayoutEffect(() => {
    const drawer = drawerRef.current;
    if (!drawer) return;
    const active = document.activeElement;
    if (assetDrawerOpen) {
      returnFocus.current = active instanceof HTMLElement && active !== document.body ? active : null;
      drawer.querySelector<HTMLElement>('[role="tab"][aria-selected="true"]')?.focus({ preventScroll: true });
    } else {
      // This drawer is nonmodal. Leave focus alone if the user has already moved elsewhere.
      if (drawer.contains(active) || active === document.body) {
        const opener = returnFocus.current;
        const target = opener?.getClientRects().length ? opener :
          Array.from(document.querySelectorAll<HTMLElement>('[data-library-trigger="true"]'))
            .find(el => el.getClientRects().length);
        target?.focus({ preventScroll: true });
      }
      returnFocus.current = null;
    }
  }, [assetDrawerOpen]);

  const submitNewFolder = async () => {
    if (creatingFolderRef.current) return;
    const trimmed = newFolderName.trim();
    if (!trimmed) return finishFolderEntry();
    creatingFolderRef.current = true;
    await createAssetFolderApi(
      trimmed,
      spaceScope,
      spaceScope === 'team' ? effectiveTeamId || null : null,
    )
      .then((res) => {
        setFolders(res);
        finishFolderEntry();
      })
      .catch((err) =>
        useRuntimeStore
          .getState()
          .showToast(err instanceof Error ? err.message : '创建目录失败', 'warning'),
      )
      .finally(() => {
        creatingFolderRef.current = false;
      });
  };

  if (!drawerPresence.mounted || typeof document === 'undefined') return null;

  const insertAssetOntoCanvas = (item: AssetItem) => {
    if (!canEditActiveCanvas) {
      showToast(readOnlyLabel, 'warning');
      return;
    }
    insertAssets([item], getViewportCenter());
  };

  const handleBatchApplyToCanvas = () => {
    if (!canEditActiveCanvas) {
      showToast(readOnlyLabel, 'warning');
      return;
    }
    const picked = assets.filter((a) => selectedAssetIds.includes(a.id));
    if (picked.length === 0) return;
    if (!insertAssets(picked, getViewportCenter()).length) return;
    setMultiSelectMode(false);
    setSelectedAssetIds([]);
    setComposerBanner({
      kind: 'delivered',
      agentText:
        activeTab === 'history'
          ? `已将 ${picked.length} 项历史内容放回当前画布`
          : `已将 ${picked.length} 项素材添加到当前画布`,
    });
  };

  const handleBatchDownloadAssets = async () => {
    if (selectedAssetIds.length === 0) return;
    try {
      await downloadBatchZipApi({
        asset_ids: selectedAssetIds,
        zipFilename:
          activeTab === 'history' ? 'lumen_history_batch.zip' : 'lumen_assets_batch.zip',
      });
    } catch (err) {
      setComposerBanner({
        kind: 'error',
        text: err instanceof Error ? err.message : '批量下载失败',
      });
    }
  };

  const handleUploadToLibrary = async (file: File | undefined) => {
    if (!file) return;
    const check = validateMediaUploadFile(file);
    if (!check.ok) {
      setComposerBanner({ kind: 'error', text: check.error || '文件格式不支持' });
      return;
    }
    try {
      await uploadAssetFile(file, {
        spaceType: spaceScope,
        folder: activeFolder,
        teamId: spaceScope === 'team' ? effectiveTeamId || null : null,
      });
      await reloadCurrentTab();
    } catch (err) {
      setComposerBanner({
        kind: 'error',
        text: err instanceof Error ? err.message : '上传素材失败',
      });
    }
  };

  const selectLabel = multiSelectMode ? copy('取消多选', '取消多選', 'Cancel') : copy('选择多项', '選取多項', 'Select');
  const allLabel = copy('全部', '全部', 'All');
  const clearSearch = copy('清空搜索', '清除搜尋', 'Clear search');
  const leftPx = (sidebarCollapsed ? 0 : sidebarWidth) + (canEditActiveCanvas ? 64 : 12);

  const confirmDialogTitle = (() => {
    if (!pendingLibraryAction) return '确认删除';
    switch (pendingLibraryAction.kind) {
      case 'move_asset_team':
        return '转移至团队素材库';
      case 'template':
        return '删除模板';
      case 'batch_templates':
        return '批量删除模板';
      case 'style_card':
        return '删除风格卡';
      case 'asset_folder':
        return '删除目录';
      case 'history_item':
        return '删除生成历史';
      case 'batch_history':
        return '批量删除生成历史';
      case 'batch_assets':
        return '批量删除素材';
      default:
        return '删除素材';
    }
  })();

  const confirmDialogDesc = (() => {
    if (!pendingLibraryAction) return '';
    switch (pendingLibraryAction.kind) {
      case 'move_asset_team':
        return `确定要将素材「${pendingLibraryAction.name}」转移至团队素材库吗？转移后将对团队成员共享可见。`;
      case 'template':
        return `确定要删除自定义模板「${pendingLibraryAction.name}」吗？删除后将无法恢复。`;
      case 'batch_templates':
        return `确定要批量删除已选中的 ${pendingLibraryAction.ids.length} 个工作流模板吗？删除后将无法恢复。`;
      case 'style_card':
        return `确定要删除自定义风格卡「${pendingLibraryAction.name}」吗？删除后将无法恢复。`;
      case 'asset_folder':
        return `确定要删除目录「${pendingLibraryAction.name}」吗？目录内的素材不会被删除，仍可在「全部目录」中查看。`;
      case 'history_item':
        return `确定要从生成历史中删除「${pendingLibraryAction.name}」吗？画布中已存在的节点不会受影响。`;
      case 'batch_history':
        return `确定要批量删除已选中的 ${pendingLibraryAction.ids.length} 条生成历史记录吗？画布中已存在的节点与已收藏到素材库的素材不会受影响。`;
      case 'batch_assets':
        return `确定要从素材库中批量删除已选中的 ${pendingLibraryAction.ids.length} 项素材吗？删除后将无法恢复。`;
      case 'asset':
        return `确定要从素材库中删除「${pendingLibraryAction.name}」吗？删除后将无法恢复。`;
    }
  })();

  return createPortal(
    <div
      ref={drawerRef}
      role="region"
      aria-label={copy('素材库', '素材庫', 'Asset library')}
      inert={!assetDrawerOpen}
      onKeyDown={(e) => {
        if (e.key !== 'Escape') e.stopPropagation();
      }}
      style={{
        zIndex: LAYERS.DOCK_DRAWER,
        // Prefer the rail, but keep both edges reachable when the sidebar is open.
        left: `clamp(12px, calc(100vw - 380px), ${leftPx}px)`,
        transformOrigin: 'left center',
      }}
      className={`fixed top-13 bottom-3 flex w-[368px] max-w-[calc(100vw-24px)] flex-col overflow-hidden rounded-[12px] border border-line-strong bg-elevated p-[18px] max-[399px]:p-3 text-[12px] text-fg shadow-lm-lg transition-[opacity,transform,left] duration-180 ease-[cubic-bezier(0.2,0.8,0.2,1)] ${
        drawerPresence.active
          ? 'translate-x-0 scale-100 opacity-100'
          : 'pointer-events-none -translate-x-2 scale-[0.98] opacity-0'
      }`}
    >
      <input
        ref={uploadInputRef}
        type="file"
        accept="image/*,video/*,audio/*,text/*,.txt,.md,.csv,.json"
        className="hidden"
        onChange={(e) => {
          void handleUploadToLibrary(e.target.files?.[0]);
          e.target.value = '';
        }}
      />

      {/* Top Header */}
      <div className="flex items-center justify-between gap-2">
        <SegmentedControl<LibraryTab>
          ariaLabel={copy('素材类型', '素材類型', 'Library section')}
          fullWidth
          size="sm"
          value={activeTab}
          onChange={(next) => {
            setMultiSelectMode(false);
            setSelectedAssetIds([]);
            setSelectedTemplateIds([]);
            setAddingFolder(false);
            setNewFolderName('');
            setEditingTemplateId(null);
            setEditTemplateName('');
            setEditTemplateDesc('');
            setEditTemplateTags('');
            setComposing(false);
            setSearchKw('');
            setCommittedSearchKw('');
            submittedSearchKwRef.current = '';
            openLibraryDrawer(true, next);
          }}
          options={[
            { value: 'assets', label: copy('素材', '素材', 'Assets'), icon: <Bookmark className="h-3 w-3 shrink-0" /> },
            {
              value: 'templates',
              label: copy('模板', '範本', 'Templates'),
              icon: <LayoutTemplate className="h-3 w-3 shrink-0" />,
            },
            {
              value: 'styles',
              label: copy('风格', '風格', 'Styles'),
              icon: <Palette className="h-3 w-3 shrink-0" />,
            },
            {
              value: 'history',
              label: copy('历史', '歷史', 'History'),
              icon: <History className="h-3 w-3 shrink-0" />,
            },
          ]}
          className="min-w-0 flex-wrap [&>button]:flex-auto [&>button]:gap-1 [&>button]:px-1.5 max-[349px]:[&>button]:px-1 max-[399px]:[&>button>svg]:hidden"
        />

        <IconButton
          size="sm"
          onClick={() => openLibraryDrawer(false)}
          aria-label={copy('关闭素材库', '關閉素材庫', 'Close asset library')}
          className="lm-dismiss -mr-1 min-h-[28px] min-w-[28px]"
        >
          <X className="h-4 w-4" />
        </IconButton>
      </div>

      {/* Personal / Team Scope Bar (for Assets) */}
      {activeTab === 'assets' && (
        <div className="mt-2.5 flex items-center justify-between gap-2">
          <SegmentedControl<SpaceType>
            ariaLabel={copy('素材空间', '素材空間', 'Asset space')}
            className="min-w-0 flex-wrap max-[399px]:[&>button]:px-1.5"
            fullWidth
            size="sm"
            value={spaceScope}
            onChange={(sp) => {
              setSpaceScope(sp);
              setActiveFolder(null);
              setAddingFolder(false);
              setNewFolderName('');
              setSelectedAssetIds([]);
            }}
            options={[
              { value: 'personal', label: copy('个人空间', '個人空間', 'Personal') },
              { value: 'team', label: copy('团队共享', '團隊共享', 'Team') },
            ]}
          />

          <Button
            variant="primary"
            size="sm"
            icon={<Upload className="h-3.5 w-3.5" />}
            onClick={() => uploadInputRef.current?.click()}
          >
            {copy('上传', '上傳', 'Upload')}
          </Button>
        </div>
      )}

      {/* Active Canvas Production Bible Bar + Search & Filters for Styles */}
      {activeTab === 'styles' && (
        <div className="mt-2.5 space-y-2">
          {hasActiveProductionBible(productionBible) && (
            <div className="flex items-center justify-between gap-2 rounded-[10px] border border-accent/30 bg-accent-soft/45 px-2.5 py-2">
              <div className="min-w-0 flex-1">
                <div className="flex items-center gap-1.5">
                  <Sparkles className="h-3 w-3 shrink-0 text-accent" />
                  <span className="text-[11px] font-semibold text-accent">
                    当前画布基调
                  </span>
                  {productionBible?.default_ratio?.trim() && (
                    <Badge tone="accent" className="!px-1.5 !py-0 !text-[10px]">
                      {productionBible.default_ratio.trim()}
                    </Badge>
                  )}
                </div>
                <div
                  title={resolveProductionBibleSubtitle(productionBible)}
                  className="mt-0.5 truncate text-[11.5px] text-fg"
                >
                  {resolveProductionBibleSubtitle(productionBible)}
                </div>
              </div>

              {canEditActiveCanvas && (
                <button
                  type="button"
                  disabled={updatingBible}
                  onClick={() => {
                    if (updatingBibleRef.current || updatingBible) return;
                    updatingBibleRef.current = true;
                    const prevSnap = JSON.stringify(
                      useCanvasStore.getState().canvasSettings?.production_bible ??
                        productionBible ??
                        null,
                    );
                    setUpdatingBible(true);
                    void updateCanvasSettings({ production_bible: null })
                      .then((ok) => {
                        if (ok) {
                          const afterBible =
                            useCanvasStore.getState().canvasSettings?.production_bible;
                          if (!hasActiveProductionBible(afterBible)) {
                            showToast('已清除当前画布基调', 'info');
                          } else if (JSON.stringify(afterBible ?? null) !== prevSnap) {
                            showToast(
                              '已清除画布级覆盖，当前恢复继承所属项目文件夹基调',
                              'info',
                            );
                          } else {
                            showToast(
                              '当前基调继承自所属项目文件夹，画布级无额外覆盖',
                              'info',
                            );
                          }
                        }
                      })
                      .finally(() => {
                        updatingBibleRef.current = false;
                        setUpdatingBible(false);
                      });
                  }}
                  className="shrink-0 rounded-[6px] border border-line bg-panel/90 px-2 py-1 text-[11px] font-medium text-fg-muted transition-colors hover:border-line-strong hover:text-fg disabled:opacity-45 cursor-pointer"
                >
                  清除
                </button>
              )}
            </div>
          )}

          <div className="flex items-center gap-1.5">
            <div className="flex h-8 min-w-0 flex-1 items-center gap-1.5 rounded-[8px] border border-line bg-control px-2.5 transition-colors focus-within:border-accent focus-within:bg-panel">
              <Search className="h-3.5 w-3.5 shrink-0 text-fg-faint" />
              <input
                type="text"
                value={searchKw}
                onCompositionStart={() => {
                  setComposing(true);
                }}
                onCompositionEnd={(e) => {
                  setComposing(false);
                  setSearchKw(e.currentTarget.value);
                  setCommittedSearchKw(e.currentTarget.value);
                }}
                onChange={(e) => {
                  const nextVal = e.target.value;
                  setSearchKw(nextVal);
                  const nativeComposing = Boolean(
                    (e.nativeEvent as InputEvent | undefined)?.isComposing,
                  );
                  if (!isImeComposingRef.current && !nativeComposing) {
                    setCommittedSearchKw(nextVal);
                  }
                }}
                onKeyDown={(e) => {
                  if (
                    isImeComposingRef.current ||
                    e.nativeEvent.isComposing ||
                    e.keyCode === 229
                  ) {
                    return;
                  }
                  if (e.key === 'Enter') {
                    const nextKw = searchKw.trim();
                    setCommittedSearchKw(nextKw);
                    submittedSearchKwRef.current = nextKw;
                    void reloadCurrentTab(nextKw, {
                      silent: styleCards.length > 0 || knownStyleCardsRef.current.size > 0,
                    });
                  }
                }}
                placeholder={copy('搜索风格或媒介', '搜尋風格或媒介', 'Search styles')}
                className="min-w-0 flex-1 bg-transparent text-[12px] text-fg placeholder:text-fg-faint outline-none"
              />
              {searchKw && (
                <button
                  type="button"
                  aria-label={clearSearch}
                  onClick={e => {
                    e.currentTarget.parentElement?.querySelector('input')?.focus();
                    setComposing(false);
                    setSearchKw('');
                    setCommittedSearchKw('');
                    submittedSearchKwRef.current = '';
                    void reloadCurrentTab('', {
                      silent: knownStyleCardsRef.current.size > 0,
                    });
                  }}
                  className="text-fg-faint hover:text-fg cursor-pointer"
                >
                  <X className="h-3 w-3" />
                </button>
              )}
            </div>

            <Button
              variant="primary"
              size="sm"
              icon={<Plus className="h-3.5 w-3.5" />}
              onClick={() =>
                setStyleEditorState({ open: true, mode: 'create', card: null })
              }
              className="shrink-0 !px-2.5"
            >
              {copy('萃取/新建', '擷取/新增', 'New style')}
            </Button>
          </div>

          <div className="relative">
            <div
              ref={styleChipsScrollRef}
              onScroll={updateStyleChipsRightFade}
              className="flex items-center gap-1.5 overflow-x-auto pr-5 pb-0.5 [scrollbar-width:none] [&::-webkit-scrollbar]:hidden"
            >
              {styleFilters(copy).map((chip) => (
                <Chip
                  key={chip.id}
                  active={styleFilter === chip.id}
                  aria-pressed={styleFilter === chip.id}
                  onClick={() => {
                    const nextKw = searchKw.trim();
                    setCommittedSearchKw(nextKw);
                    const kwChanged = nextKw !== submittedSearchKwRef.current;
                    submittedSearchKwRef.current = nextKw;
                    if (styleFilter !== chip.id) {
                      setStyleFilter(chip.id);
                    } else if (kwChanged) {
                      void reloadCurrentTab(nextKw, {
                        silent: styleCards.length > 0 || knownStyleCardsRef.current.size > 0,
                      });
                    }
                  }}
                  className="shrink-0 !h-[25px] !px-2.5 !text-[11.5px]"
                >
                  {chip.label}
                </Chip>
              ))}
            </div>
            {showStyleChipsRightFade && (
              <div
                aria-hidden="true"
                className="pointer-events-none absolute inset-y-0 right-0 w-7 bg-gradient-to-l from-elevated via-elevated/85 to-transparent"
              />
            )}
          </div>
        </div>
      )}

      {/* Search & Scope Filters for Templates */}
      {activeTab === 'templates' && (
        <div className="mt-2.5 space-y-2">
          <div className="flex h-8 items-center gap-2 rounded-[8px] border border-line bg-control px-2.5 transition-colors focus-within:border-accent focus-within:bg-panel">
            <Search className="h-3.5 w-3.5 shrink-0 text-fg-faint" />
            <input
              type="text"
              value={searchKw}
              onCompositionStart={() => {
                setComposing(true);
              }}
              onCompositionEnd={(e) => {
                setComposing(false);
                setSearchKw(e.currentTarget.value);
                setCommittedSearchKw(e.currentTarget.value);
              }}
              onChange={(e) => {
                const nextVal = e.target.value;
                setSearchKw(nextVal);
                const nativeComposing = Boolean(
                  (e.nativeEvent as InputEvent | undefined)?.isComposing,
                );
                if (!isImeComposingRef.current && !nativeComposing) {
                  setCommittedSearchKw(nextVal);
                }
              }}
              placeholder={copy('搜索模板', '搜尋範本', 'Search templates')}
              className="min-w-0 flex-1 bg-transparent text-[12px] text-fg placeholder:text-fg-faint outline-none"
            />
            {searchKw && (
              <button
                type="button"
                aria-label={clearSearch}
                onClick={e => {
                  e.currentTarget.parentElement?.querySelector('input')?.focus();
                  setComposing(false);
                  setSearchKw('');
                  setCommittedSearchKw('');
                }}
                className="text-fg-faint hover:text-fg cursor-pointer"
              >
                <X className="h-3 w-3" />
              </button>
            )}
          </div>

          <div className="flex items-center justify-between gap-2">
            <div className="flex flex-wrap items-center gap-1.5">
              {(
                [
                  { id: 'all', label: copy('全部', '全部', 'All') },
                  { id: 'mine', label: copy('我的', '我的', 'Mine') },
                  { id: 'team', label: copy('团队', '團隊', 'Team') },
                ] as { id: TemplateScopeFilter; label: string }[]
              ).map((sc) => (
                <Chip
                  key={sc.id}
                  active={templateScope === sc.id}
                  aria-pressed={templateScope === sc.id}
                  onClick={() => setTemplateScope(sc.id)}
                >
                  {sc.label}
                </Chip>
              ))}
            </div>

            <Button
              variant={multiSelectMode ? 'secondary' : 'ghost'}
              size="sm"
              icon={<CheckSquare className="h-3 w-3" />}
              onClick={toggleMultiSelectMode}
            >
              {selectLabel}
            </Button>
          </div>
        </div>
      )}

      {/* Search & Filters for Assets / History */}
      {(activeTab === 'assets' || activeTab === 'history') && (
        <div className="mt-2.5 space-y-2">
          <div className="flex h-8 items-center gap-2 rounded-[8px] border border-line bg-control px-2.5 transition-colors focus-within:border-accent focus-within:bg-panel">
            <Search className="h-3.5 w-3.5 shrink-0 text-fg-faint" />
            <input
              type="text"
              value={searchKw}
              onCompositionStart={() => {
                setComposing(true);
              }}
              onCompositionEnd={(e) => {
                setComposing(false);
                const val = e.currentTarget.value;
                setSearchKw(val);
                setCommittedSearchKw(val);
              }}
              onChange={(e) => {
                const nextVal = e.target.value;
                setSearchKw(nextVal);
                const nativeComposing = Boolean(
                  (e.nativeEvent as InputEvent | undefined)?.isComposing,
                );
                if (!isImeComposingRef.current && !nativeComposing) {
                  setCommittedSearchKw(nextVal);
                }
              }}
              onKeyDown={(e) => {
                if (
                  isImeComposingRef.current ||
                  e.nativeEvent.isComposing ||
                  e.keyCode === 229
                ) {
                  return;
                }
                if (e.key === 'Enter') {
                  const nextKw = searchKw.trim();
                  setCommittedSearchKw(nextKw);
                  submittedSearchKwRef.current = nextKw;
                  void reloadCurrentTab(nextKw);
                }
              }}
              placeholder={copy('搜索标题或提示词', '搜尋標題或提示詞', 'Search titles or prompts')}
              className="min-w-0 flex-1 bg-transparent text-[12px] text-fg placeholder:text-fg-faint outline-none"
            />
            {searchKw && (
              <button
                type="button"
                aria-label={clearSearch}
                onClick={e => {
                  e.currentTarget.parentElement?.querySelector('input')?.focus();
                  setComposing(false);
                  setSearchKw('');
                  setCommittedSearchKw('');
                  submittedSearchKwRef.current = '';
                  void reloadCurrentTab('');
                }}
                className="text-fg-faint hover:text-fg cursor-pointer"
              >
                <X className="h-3 w-3" />
              </button>
            )}
          </div>

          {activeTab === 'history' && (
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex flex-wrap items-center gap-1.5">
                {(
                  [
                    { id: 'all', label: copy('所有项目', '所有專案', 'All projects') },
                    { id: 'current', label: copy('当前画布', '目前畫布', 'This canvas') },
                  ] as const
                ).map((sc) => (
                  <Chip
                    key={sc.id}
                    active={historyProjectScope === sc.id}
                    aria-pressed={historyProjectScope === sc.id}
                    onClick={() => setHistoryProjectScope(sc.id)}
                  >
                    {sc.label}
                  </Chip>
                ))}
              </div>
              <Button
                variant={multiSelectMode ? 'secondary' : 'ghost'}
                size="sm"
                icon={<CheckSquare className="h-3 w-3" />}
                onClick={toggleMultiSelectMode}
              >
                {selectLabel}
              </Button>
            </div>
          )}

          {activeTab === 'assets' && (
            <div className="flex items-start justify-between gap-2">
              <div className="flex min-w-0 flex-1 flex-wrap items-center gap-1.5">
                <Chip active={activeFolder === null} aria-pressed={activeFolder === null} onClick={() => setActiveFolder(null)}>
                  {copy('全部目录', '所有資料夾', 'All folders')}
                </Chip>

                {folders.map((fld) => {
                  const isSelected = activeFolder === fld;
                  return (
                    <div
                      key={fld}
                      className={`group/fld inline-flex h-[26px] items-center gap-1 rounded-[6px] border pr-1 pl-2 text-[12px] font-medium transition-colors ${
                        isSelected
                          ? 'border-accent/40 bg-accent-soft text-accent'
                          : 'border-line bg-control text-fg-muted hover:border-line-strong hover:text-fg'
                      }`}
                    >
                      <button
                        type="button"
                        aria-pressed={isSelected}
                        onClick={() => setActiveFolder(fld)}
                        className="inline-flex items-center gap-1 cursor-pointer"
                      >
                        <Folder className="h-3 w-3 shrink-0" />
                        <span className="max-w-[104px] truncate">{fld}</span>
                      </button>
                      <button
                        type="button"
                        title={copy(`删除目录「${fld}」`, `刪除資料夾「${fld}」`, `Delete folder “${fld}”`)}
                        onClick={(e) => {
                          e.stopPropagation();
                          setPendingLibraryAction({
                            kind: 'asset_folder',
                            id: fld,
                            name: fld,
                          });
                        }}
                        className={`flex h-4 w-4 items-center justify-center rounded-[4px] transition-colors cursor-pointer ${
                          isSelected
                            ? 'text-accent/80 hover:bg-accent/15 hover:text-accent'
                            : 'text-fg-faint opacity-70 group-hover/fld:opacity-100 hover:bg-danger/12 hover:text-danger'
                        }`}
                      >
                        <X className="h-2.5 w-2.5" />
                      </button>
                    </div>
                  );
                })}

                {addingFolder ? (
                  <div
                    ref={newFolderWrapRef}
                    onBlur={e => {
                      if (!creatingFolderRef.current && !e.currentTarget.contains(e.relatedTarget)) {
                        setAddingFolder(false);
                        setNewFolderName('');
                      }
                    }}
                    className="inline-flex h-[26px] items-center gap-1 rounded-[6px] border border-accent bg-panel pr-1 pl-2"
                  >
                    <input
                      type="text"
                      autoFocus
                      value={newFolderName}
                      onChange={(e) => setNewFolderName(e.target.value)}
                      onKeyDown={(e) => {
                        if (e.nativeEvent.isComposing || e.keyCode === 229) return;
                        if (e.key === 'Enter') {
                          e.preventDefault();
                          e.stopPropagation();
                          void submitNewFolder();
                        }
                      }}
                      aria-label={copy('目录名', '資料夾名稱', 'Folder name')}
                      placeholder={copy('目录名', '資料夾名稱', 'Folder name')}
                      className="w-20 bg-transparent text-[11px] text-fg placeholder:text-fg-faint outline-none"
                    />
                    {newFolderName.trim() && (
                      <button
                        type="button"
                        title={copy('确认创建', '確認建立', 'Create folder')}
                        onMouseDown={e => e.preventDefault()}
                        onClick={() => void submitNewFolder()}
                        className="flex h-4 w-4 items-center justify-center rounded-[4px] text-accent hover:bg-accent-soft cursor-pointer"
                      >
                        <Check className="h-2.5 w-2.5" />
                      </button>
                    )}
                    <button
                      type="button"
                      title={copy('取消', '取消', 'Cancel')}
                      onMouseDown={e => e.preventDefault()}
                      onClick={finishFolderEntry}
                      className="flex h-4 w-4 items-center justify-center rounded-[4px] text-fg-faint hover:bg-hover hover:text-fg cursor-pointer"
                    >
                      <X className="h-2.5 w-2.5" />
                    </button>
                  </div>
                ) : (
                  <Chip
                    data-new-folder
                    onClick={() => setAddingFolder(true)}
                    className="px-2"
                  >
                    <FolderPlus className="h-3 w-3" />
                    <span>{copy('新目录', '新增資料夾', 'New folder')}</span>
                  </Chip>
                )}
              </div>

              <Button
                variant={multiSelectMode ? 'secondary' : 'ghost'}
                size="sm"
                icon={<CheckSquare className="h-3 w-3" />}
                onClick={toggleMultiSelectMode}
              >
                {selectLabel}
              </Button>
            </div>
          )}

          {/* Modality Filter Chips with monochrome linear icons */}
          <div className="flex flex-wrap items-center gap-1">
            {[
              { k: '', l: allLabel, Icon: null },
              { k: 'image', l: copy('图片', '圖片', 'Images'), Icon: ImageIcon },
              { k: 'video', l: copy('视频', '影片', 'Video'), Icon: Video },
              { k: 'audio', l: copy('音频', '音訊', 'Audio'), Icon: Music },
              { k: 'text', l: copy('文本', '文字', 'Text'), Icon: FileText },
            ].map((tab) => {
              const TabIcon = tab.Icon;
              return (
                <Chip
                  key={tab.k}
                  active={mediaFilter === tab.k}
                  aria-pressed={mediaFilter === tab.k}
                  onClick={() => setMediaFilter(tab.k)}
                  className="px-2 text-[11px]"
                >
                  {TabIcon && (
                    <TabIcon className="h-3 w-3 shrink-0 opacity-75" strokeWidth={1.75} />
                  )}
                  <span>{tab.l}</span>
                </Chip>
              );
            })}
          </div>
        </div>
      )}

      {/* Main Scrollable Content */}
      <div className="mt-3 min-h-0 flex-1 overflow-y-auto pr-0.5">
        {loadError && !loading && (
          <div className="mb-2.5 flex items-center justify-between gap-2 rounded-[8px] border border-danger/30 bg-danger/10 px-2.5 py-2 text-[12px] text-danger">
            <span className="min-w-0 flex-1 truncate">{loadError}</span>
            <button
              type="button"
              onClick={() => void reloadCurrentTab()}
              className="shrink-0 font-medium underline underline-offset-2 hover:opacity-80 cursor-pointer"
            >
              重试
            </button>
          </div>
        )}
        {loading ? (
          activeTab === 'templates' || activeTab === 'styles' ? (
            <div className="space-y-2.5">
              <Skeleton className="h-24 w-full rounded-[10px]" />
              <Skeleton className="h-24 w-full rounded-[10px]" />
              <Skeleton className="h-24 w-full rounded-[10px]" />
            </div>
          ) : (
            <div className="grid grid-cols-2 gap-2.5">
              <Skeleton className="h-32 w-full rounded-[10px]" />
              <Skeleton className="h-32 w-full rounded-[10px]" />
              <Skeleton className="h-32 w-full rounded-[10px]" />
              <Skeleton className="h-32 w-full rounded-[10px]" />
            </div>
          )
        ) : activeTab === 'styles' ? (
          displayedStyleCards.length === 0 ? (
            <EmptyState
              icon={<Palette className="h-5 w-5" />}
              title={
                committedSearchKw.trim()
                  ? copy('未找到匹配的风格或媒介规范', '找不到符合的風格或媒介規格', 'No matching styles or formats')
                  : styleFilter === 'mine_team'
                    ? copy('暂无个人或团队专属风格卡', '尚無個人或團隊風格卡', 'No personal or team styles yet')
                    : copy('暂无匹配的风格卡', '尚無符合的風格卡', 'No matching styles')
              }
              action={
                <Button
                  variant="secondary"
                  size="sm"
                  icon={<Sparkles className="h-3.5 w-3.5" />}
                  onClick={() =>
                    setStyleEditorState({ open: true, mode: 'create', card: null })
                  }
                >
                  AI 萃取 / 新建风格卡
                </Button>
              }
              className="py-8"
            />
          ) : (
            <div className="space-y-2.5">
              {displayedStyleCards.map((card) => {
                const isAttached = composerStyleRefs.some(
                  (r) => r.style_id === card.style_id,
                );
                const isBibleActive =
                  productionBible?.preset_style_id === card.style_id ||
                  productionBible?.preset_format_id === card.style_id;
                const isExpanded = Boolean(expandedStyleIds[card.style_id]);
                const detailsLabel = isExpanded ? copy('收起详情', '收起詳情', 'Hide details') : copy('展开详情', '展開詳情', 'Show details');
                const saveCopyLabel = copy('另存为副本', '另存為副本', 'Save a copy');
                const styleLabel = isBibleActive ? copy('已设基调', '已設基調', 'Style set') : copy('设为基调', '設為基調', 'Set canvas style');
                const referenceLabel = copy('本轮参考', '本輪參考', 'This turn only');
                const matchedTeamName =
                  card.space_type === 'team' && teams.length > 1 && card.team_id
                    ? teams.find((t) => t.id === card.team_id)?.name
                    : undefined;

                return (
                  <div
                    key={card.style_id}
                    role="group"
                    aria-label={card.title}
                    className={`rounded-[11px] border bg-panel p-3 transition-colors ${
                      isAttached || isBibleActive
                        ? 'border-accent/45 ring-1 ring-accent-ring'
                        : 'border-line hover:border-line-strong'
                    }`}
                  >
                    {/* Header: Title + Edit/Delete Icon Buttons */}
                    <div className="flex items-start justify-between gap-2">
                      <div className="min-w-0 flex-1">
                        <div className="flex items-center gap-1.5 text-[13px] font-semibold text-fg">
                          <span className="truncate">{card.title}</span>
                        </div>
                        <div className="mt-1.5 flex flex-wrap items-center gap-1">
                          {card.space_type === 'team' ? (
                            <Badge tone="info">
                              <Users className="h-2.5 w-2.5" />
                              <span className="max-w-[116px] truncate">
                                {matchedTeamName ? `团队 · ${matchedTeamName}` : '团队'}
                              </span>
                            </Badge>
                          ) : card.space_type === 'personal' ? (
                            <Badge tone="accent">{copy('个人', '個人', 'Personal')}</Badge>
                          ) : (
                            <Badge tone="neutral">{copy('内置 · 只读', '內建 · 唯讀', 'Built-in · read-only')}</Badge>
                          )}

                          <Badge tone="neutral">{card.category_label}</Badge>

                          {card.default_ratio && (
                            <Badge tone="neutral">{card.default_ratio}</Badge>
                          )}

                          {isBibleActive && <Badge tone="ok">当前基调</Badge>}
                        </div>
                      </div>

                      {(card.can_edit || card.can_delete) && (
                        <div className="flex shrink-0 items-center gap-0.5">
                          {card.can_edit && (
                            <IconButton
                              size="xs"
                              title="编辑风格卡"
                              onClick={() =>
                                setStyleEditorState({
                                  open: true,
                                  mode: 'edit',
                                  card,
                                })
                              }
                            >
                              <Pencil className="h-3.5 w-3.5" />
                            </IconButton>
                          )}
                          {card.can_delete && (
                            <IconButton
                              size="xs"
                              tone="danger"
                              title="删除风格卡"
                              onClick={() =>
                                setPendingLibraryAction({
                                  kind: 'style_card',
                                  id: card.style_id,
                                  name: card.title,
                                })
                              }
                            >
                              <Trash2 className="h-3.5 w-3.5" />
                            </IconButton>
                          )}
                        </div>
                      )}
                    </div>

                    {/* Preview Thumbnails Strip */}
                    {card.preview_image_urls && card.preview_image_urls.length > 0 && (
                      <div className="mt-2 flex items-center gap-1.5 overflow-x-auto">
                        {card.preview_image_urls.slice(0, 4).map((url, idx) => (
                          <div
                            key={`${card.style_id}_thumb_${idx}`}
                            className="h-14 w-14 shrink-0 overflow-hidden rounded-[7px] border border-line bg-control"
                          >
                            <MediaThumbPreview
                              url={url}
                              modality="image"
                              alt={`${card.title} 样图 ${idx + 1}`}
                              className="h-full w-full object-cover"
                            />
                          </div>
                        ))}
                      </div>
                    )}

                    {/* Summary L0 */}
                    {card.summary_l0 && (
                      <p className="mt-2 text-[12px] leading-relaxed text-fg-muted">
                        {card.summary_l0}
                      </p>
                    )}

                    {/* Expandable Details */}
                    {isExpanded && (
                      <div className="mt-2.5 space-y-1.5 rounded-[8px] border border-line bg-control/45 p-2.5 text-[11.5px] leading-relaxed">
                        {card.optical_and_color && (
                          <div>
                            <span className="font-semibold text-fg">色板光影：</span>
                            <span className="text-fg-muted">
                              {card.optical_and_color}
                            </span>
                          </div>
                        )}
                        {card.camera_and_staging && (
                          <div>
                            <span className="font-semibold text-fg">镜头调度：</span>
                            <span className="text-fg-muted">
                              {card.camera_and_staging}
                            </span>
                          </div>
                        )}
                        {card.safe_zones_and_specs && (
                          <div>
                            <span className="font-semibold text-fg">版式负空间：</span>
                            <span className="text-fg-muted">
                              {card.safe_zones_and_specs}
                            </span>
                          </div>
                        )}
                        {card.pacing_and_sound && (
                          <div>
                            <span className="font-semibold text-fg">节拍声效：</span>
                            <span className="text-fg-muted">
                              {card.pacing_and_sound}
                            </span>
                          </div>
                        )}
                      </div>
                    )}

                    {/* Action Bar */}
                    <div className="mt-2.5 flex flex-wrap items-center justify-between gap-1.5 border-t border-line/70 pt-2">
                      <button
                        type="button"
                        aria-expanded={isExpanded}
                        aria-label={`${detailsLabel} · ${card.title}`}
                        onClick={() =>
                          setExpandedStyleIds((prev) => ({
                            ...prev,
                            [card.style_id]: !prev[card.style_id],
                          }))
                        }
                        className="inline-flex items-center gap-0.5 text-[11px] font-medium text-fg-faint hover:text-fg cursor-pointer"
                      >
                        <span>{detailsLabel}</span>
                        {isExpanded ? (
                          <ChevronUp className="h-3 w-3" />
                        ) : (
                          <ChevronDown className="h-3 w-3" />
                        )}
                      </button>

                      <div className="flex flex-wrap items-center gap-1">
                        <button
                          type="button"
                          aria-label={`${saveCopyLabel} · ${card.title}`}
                          title={copy('复制为个人或团队风格卡', '複製為個人或團隊風格卡', 'Copy to personal or team styles')}
                          onClick={() =>
                            setStyleEditorState({
                              open: true,
                              mode: 'fork',
                              card,
                            })
                          }
                          className="inline-flex h-6.5 items-center gap-1 rounded-[6px] border border-line bg-control/75 px-2 text-[11px] font-medium text-fg-muted transition-colors hover:border-line-strong hover:bg-panel hover:text-fg cursor-pointer"
                        >
                          <Copy className="h-3 w-3" />
                          <span>{saveCopyLabel}</span>
                        </button>

                        {canEditActiveCanvas && (
                          <button
                            type="button"
                            disabled={updatingBible}
                            aria-label={`${styleLabel} · ${card.title}`}
                            aria-pressed={isBibleActive}
                            title={
                              isBibleActive
                                ? copy('取消画布基调', '取消畫布基調', 'Remove canvas style')
                                : copy('设为当前画布基调', '設為目前畫布基調', 'Set as canvas style')
                            }
                            onClick={() => {
                              if (updatingBibleRef.current || updatingBible) return;
                              updatingBibleRef.current = true;
                              const prevSnap = JSON.stringify(
                                useCanvasStore.getState().canvasSettings?.production_bible ??
                                  productionBible ??
                                  null,
                              );
                              let wasActive = isBibleActive;
                              setUpdatingBible(true);
                              void updateCanvasSettings((prev) => {
                                const curBible = prev.production_bible;
                                wasActive =
                                  curBible?.preset_style_id === card.style_id ||
                                  curBible?.preset_format_id === card.style_id;
                                return {
                                  production_bible: buildProductionBibleFromStyleCard(
                                    card,
                                    curBible,
                                    knownStyleCardsRef.current,
                                    { unset: wasActive },
                                  ),
                                };
                              })
                                .then((ok) => {
                                  if (ok) {
                                    if (!wasActive) {
                                      showToast(
                                        `已将「${card.title}」设为当前画布基调`,
                                        'success',
                                      );
                                    } else {
                                      const afterBible =
                                        useCanvasStore.getState().canvasSettings
                                          ?.production_bible;
                                      const stillHasThisPreset =
                                        afterBible?.preset_style_id === card.style_id ||
                                        afterBible?.preset_format_id === card.style_id;
                                      if (!stillHasThisPreset) {
                                        showToast(
                                          `已取消「${card.title}」的画布基调`,
                                          'info',
                                        );
                                      } else if (
                                        JSON.stringify(afterBible ?? null) !== prevSnap
                                      ) {
                                        showToast(
                                          `已清除「${card.title}」的画布级覆盖，当前继承所属项目文件夹基调`,
                                          'info',
                                        );
                                      } else {
                                        showToast(
                                          `「${card.title}」继承自所属项目文件夹基调，画布级无额外覆盖`,
                                          'info',
                                        );
                                      }
                                    }
                                  }
                                })
                                .finally(() => {
                                  updatingBibleRef.current = false;
                                  setUpdatingBible(false);
                                });
                            }}
                            className={`inline-flex h-6.5 items-center gap-1 rounded-[6px] border px-2 text-[11px] font-medium transition-colors disabled:opacity-45 cursor-pointer ${
                              isBibleActive
                                ? 'border-ok/35 bg-ok/12 text-ok hover:border-ok/55'
                                : 'border-line bg-control/75 text-fg-muted hover:border-line-strong hover:bg-panel hover:text-fg'
                            }`}
                          >
                            {isBibleActive && <Check className="h-3 w-3" />}
                            <span>{styleLabel}</span>
                          </button>
                        )}

                        <button
                          type="button"
                          disabled={!canEditActiveCanvas && !isAttached}
                          aria-label={`${referenceLabel} · ${card.title}`}
                          aria-pressed={isAttached}
                          title={
                            !canEditActiveCanvas && !isAttached
                              ? copy('添加参考需要编辑权限', '加入參考需要編輯權限', 'Edit access required to add a reference')
                              : isAttached
                                ? copy('移除本轮参考', '移除本輪參考', 'Remove from this turn')
                                : copy('仅用于下一条消息', '僅用於下一則訊息', 'Next message only')
                          }
                          onClick={() => {
                            if (isAttached) {
                              removeComposerStyleRef(card.style_id);
                              showToast('已移除本轮风格参考', 'info');
                              return;
                            }
                            if (!canEditActiveCanvas) return;
                            const outcome = attachComposerStyleRef({
                              style_id: card.style_id,
                              title: card.title,
                              kind: card.kind,
                              space_type: card.space_type,
                              default_ratio: card.default_ratio ?? null,
                            });
                            if (outcome === 'limit') {
                              showToast('单轮最多同时附加 3 项风格/媒介参考', 'warning');
                            } else {
                              showToast('已添加本轮风格参考', 'success');
                            }
                          }}
                          className={`inline-flex h-6.5 items-center gap-1 rounded-[6px] border px-2 text-[11px] font-medium transition-colors disabled:opacity-45 disabled:cursor-not-allowed cursor-pointer ${
                            isAttached
                              ? 'border-accent/45 bg-accent-soft text-accent'
                              : 'border-accent/25 bg-accent-soft/45 text-accent hover:border-accent/45 hover:bg-accent-soft'
                          }`}
                        >
                          {isAttached ? (
                            <Check className="h-3 w-3" />
                          ) : (
                            <Palette className="h-3 w-3" />
                          )}
                          <span>{referenceLabel}</span>
                        </button>
                      </div>
                    </div>
                  </div>
                );
              })}
            </div>
          )
        ) : activeTab === 'templates' ? (
          filteredTemplates.length === 0 ? (
            <EmptyState
              icon={<LayoutTemplate className="h-5 w-5" />}
              title={committedSearchKw.trim() ? copy('未找到匹配的工作流模板', '找不到符合的範本', 'No matching templates') : copy('暂无工作流模板', '尚無工作流程範本', 'No templates yet')}
              className="py-10"
            />
          ) : (
            <div className="space-y-2">
              {filteredTemplates.map((tpl) => {
                const canDeleteTpl = isTemplateDeletable(tpl);
                const isEditingTpl = editingTemplateId === tpl.id;
                const checked = selectedTemplateIds.includes(tpl.id);
                const nodeCount = tpl.graph_data?.nodes?.length ?? 0;
                const edgeCount = tpl.graph_data?.edges?.length ?? 0;
                const modalitySummary = summarizeTemplateModalities(tpl.graph_data?.nodes);
                const groupColorDot =
                  tpl.graph_data?.group_color && tpl.graph_data.group_color !== 'slate'
                    ? (GROUP_DOT_COLOR[tpl.graph_data.group_color] ?? 'var(--lm-fg-faint)')
                    : null;

                const handleSaveTemplateEdit = async () => {
                  if (savingTemplateEdit) return;
                  const cleanName = editTemplateName.trim();
                  if (!cleanName) {
                    showToast('模板名称不能为空', 'warning');
                    return;
                  }
                  const parsedTags = parseTemplateTagsInput(editTemplateTags);
                  setSavingTemplateEdit(true);
                  try {
                    const updated = await updateTemplateApi(tpl.id, {
                      name: cleanName,
                      description: editTemplateDesc.trim(),
                      tags: parsedTags,
                    });
                    setTemplates((prev) =>
                      prev.map((item) => (item.id === updated.id ? updated : item)),
                    );
                    setEditingTemplateId(null);
                    setEditTemplateName('');
                    setEditTemplateDesc('');
                    setEditTemplateTags('');
                    showToast('已更新模板信息', 'success');
                  } catch (err) {
                    showToast(
                      err instanceof Error ? err.message : '更新模板失败',
                      'warning',
                    );
                  } finally {
                    setSavingTemplateEdit(false);
                  }
                };

                const parsedEditTags = isEditingTpl
                  ? parseTemplateTagsInput(editTemplateTags)
                  : [];

                return (
                  <div
                    key={tpl.id}
                    onClick={() => {
                      if (!multiSelectMode) return;
                      if (!canDeleteTpl) {
                        showToast('内置公共模板或他人创建的团队模板无法删除', 'warning');
                        return;
                      }
                      setSelectedTemplateIds((prev) =>
                        prev.includes(tpl.id)
                          ? prev.filter((x) => x !== tpl.id)
                          : [...prev, tpl.id],
                      );
                    }}
                    className={`rounded-[10px] border bg-panel p-3 transition-colors ${
                      multiSelectMode
                        ? canDeleteTpl
                          ? checked
                            ? 'border-accent ring-2 ring-accent-ring cursor-pointer'
                            : 'border-line hover:border-line-strong cursor-pointer'
                          : 'border-line opacity-60 cursor-not-allowed'
                        : isEditingTpl
                          ? 'border-accent'
                          : 'border-line hover:border-line-strong'
                    }`}
                  >
                    {isEditingTpl ? (
                      <div
                        className="space-y-2"
                        onClick={(e) => e.stopPropagation()}
                      >
                        <input
                          type="text"
                          autoFocus
                          maxLength={120}
                          disabled={savingTemplateEdit}
                          value={editTemplateName}
                          onChange={(e) => setEditTemplateName(e.target.value)}
                          onKeyDown={(e) => {
                            if (e.nativeEvent.isComposing || e.keyCode === 229) return;
                            if (e.key === 'Enter') {
                              e.preventDefault();
                              void handleSaveTemplateEdit();
                            } else if (e.key === 'Escape') {
                              e.preventDefault();
                              e.stopPropagation();
                              if (!savingTemplateEdit) setEditingTemplateId(null);
                            }
                          }}
                          placeholder="模板名称"
                          className="h-8 w-full rounded-[7px] border border-line bg-control px-2.5 text-[12px] font-medium text-fg outline-none transition-colors focus:border-accent focus:bg-panel"
                        />
                        <textarea
                          rows={2}
                          maxLength={500}
                          disabled={savingTemplateEdit}
                          value={editTemplateDesc}
                          onChange={(e) => setEditTemplateDesc(e.target.value)}
                          onKeyDown={(e) => {
                            if (e.nativeEvent.isComposing || e.keyCode === 229) return;
                            if ((e.metaKey || e.ctrlKey) && e.key === 'Enter') {
                              e.preventDefault();
                              void handleSaveTemplateEdit();
                            } else if (e.key === 'Escape') {
                              e.preventDefault();
                              e.stopPropagation();
                              if (!savingTemplateEdit) setEditingTemplateId(null);
                            }
                          }}
                          placeholder={shortcut('模板说明（可选，Cmd/Ctrl+Enter 保存）...')}
                          className="w-full resize-none rounded-[7px] border border-line bg-control px-2.5 py-1.5 text-[12px] text-fg outline-none transition-colors focus:border-accent focus:bg-panel"
                        />
                        <div className="space-y-1">
                          <input
                            type="text"
                            disabled={savingTemplateEdit}
                            value={editTemplateTags}
                            onChange={(e) => setEditTemplateTags(e.target.value)}
                            onKeyDown={(e) => {
                              if (e.nativeEvent.isComposing || e.keyCode === 229) return;
                              if (e.key === 'Enter') {
                                e.preventDefault();
                                void handleSaveTemplateEdit();
                              } else if (e.key === 'Escape') {
                                e.preventDefault();
                                e.stopPropagation();
                                if (!savingTemplateEdit) setEditingTemplateId(null);
                              }
                            }}
                            placeholder="标签（逗号分隔，最多 12 个，如：分镜, 电商）"
                            className="h-7 w-full rounded-[7px] border border-line bg-control px-2.5 text-[11px] text-fg outline-none transition-colors focus:border-accent focus:bg-panel"
                          />
                          <div className="flex flex-wrap items-center justify-between gap-1 text-[10px] text-fg-faint">
                            <div className="flex flex-wrap items-center gap-1">
                              {parsedEditTags.map((tg, tIdx) => (
                                <span
                                  key={`edit_tg_${tIdx}`}
                                  className="rounded-[4px] border border-accent/25 bg-accent-soft/60 px-1.5 py-0.5 text-accent"
                                >
                                  #{tg}
                                </span>
                              ))}
                            </div>
                            <span className="shrink-0 tabular-nums">
                              {parsedEditTags.length}/12
                            </span>
                          </div>
                        </div>
                        <div className="flex items-center justify-end gap-1.5">
                          <Button
                            variant="ghost"
                            size="sm"
                            disabled={savingTemplateEdit}
                            onClick={() => setEditingTemplateId(null)}
                          >
                            取消
                          </Button>
                          <Button
                            variant="primary"
                            size="sm"
                            loading={savingTemplateEdit}
                            disabled={savingTemplateEdit || !editTemplateName.trim()}
                            onClick={() => void handleSaveTemplateEdit()}
                          >
                            保存
                          </Button>
                        </div>
                      </div>
                    ) : (
                      <>
                        <div className="flex items-start justify-between gap-2">
                          <div className="flex min-w-0 flex-1 items-start gap-2">
                            {multiSelectMode && (
                              <span
                                className={`mt-0.5 inline-flex h-4 w-4 shrink-0 items-center justify-center rounded-[5px] border transition-colors ${
                                  checked
                                    ? 'border-accent bg-accent text-accent-fg'
                                    : canDeleteTpl
                                      ? 'border-line-strong bg-control'
                                      : 'border-line bg-control/50'
                                }`}
                              >
                                {checked && <Check className="h-3 w-3" strokeWidth={2.5} />}
                              </span>
                            )}

                            <div className="min-w-0 flex-1">
                              <div className="flex items-center gap-1.5 text-[13px] font-semibold text-fg">
                                {groupColorDot && (
                                  <span
                                    style={{ backgroundColor: groupColorDot }}
                                    className="inline-block h-2 w-2 shrink-0 rounded-full"
                                  />
                                )}
                                <span className="truncate">{tpl.name}</span>
                              </div>

                              <div className="mt-1.5 flex flex-wrap items-center gap-1">
                                {tpl.space_type === 'team' ? (
                                  <Badge tone="info">
                                    <Users className="h-2.5 w-2.5" />
                                    <span>团队共享</span>
                                  </Badge>
                                ) : tpl.space_type === 'public' ? (
                                  <Badge tone="neutral">官方模板</Badge>
                                ) : (
                                  <Badge tone="neutral">我的模板</Badge>
                                )}

                                <Badge tone="neutral">
                                  {nodeCount} 节点{edgeCount > 0 ? ` · ${edgeCount} 连线` : ''}
                                </Badge>

                                {modalitySummary && <Badge tone="neutral">{modalitySummary}</Badge>}
                              </div>
                            </div>
                          </div>

                          {!multiSelectMode && (
                            <div className="flex shrink-0 items-center gap-1">
                              {canDeleteTpl && (
                                <>
                                  <IconButton
                                    size="xs"
                                    title="编辑模板名称、说明和标签"
                                    onClick={() => {
                                      setEditingTemplateId(tpl.id);
                                      setEditTemplateName(tpl.name || '');
                                      setEditTemplateDesc(tpl.description || '');
                                      setEditTemplateTags((tpl.tags ?? []).join('，'));
                                    }}
                                  >
                                    <Pencil className="h-3.5 w-3.5" />
                                  </IconButton>
                                  <IconButton
                                    size="xs"
                                    tone="danger"
                                    title="删除自定义模板"
                                    onClick={() =>
                                      setPendingLibraryAction({
                                        kind: 'template',
                                        id: tpl.id,
                                        name: tpl.name,
                                      })
                                    }
                                  >
                                    <Trash2 className="h-3.5 w-3.5" />
                                  </IconButton>
                                </>
                              )}
                              <Button
                                variant="primary"
                                size="sm"
                                disabled={!canEditActiveCanvas}
                                title={
                                  !canEditActiveCanvas
                                    ? '当前画布为只读浏览模式，申请编辑权限后可应用模板'
                                    : '应用此工作流模板到当前画布'
                                }
                                onClick={() => {
                                  if (!canEditActiveCanvas) {
                                    showToast(
                                      readOnlyLabel,
                                      'warning',
                                    );
                                    return;
                                  }
                                  applyWorkflowTemplate(tpl, getViewportCenter());
                                  setComposerBanner({
                                    kind: 'delivered',
                                    agentText: `已将模板「${tpl.name}」作为节点组添加到画布`,
                                  });
                                }}
                              >
                                应用
                              </Button>
                            </div>
                          )}
                        </div>
                        {tpl.description && (
                          <p className="mt-2 text-[12px] leading-relaxed text-fg-muted">
                            {tpl.description}
                          </p>
                        )}
                        {tpl.tags && tpl.tags.length > 0 && (
                          <div className="mt-1.5 flex flex-wrap items-center gap-1">
                            {tpl.tags.map((tg, tIdx) => (
                              <span
                                key={`${tpl.id}_tag_${tIdx}`}
                                className="inline-flex max-w-[140px] truncate rounded-[5px] border border-accent/25 bg-accent-soft/60 px-1.5 py-0.5 text-[10px] font-medium text-accent"
                              >
                                #{tg}
                              </span>
                            ))}
                          </div>
                        )}
                      </>
                    )}
                  </div>
                );
              })}
            </div>
          )
        ) : assets.length === 0 ? (
          <EmptyState
            icon={
              activeTab === 'history' ? (
                <History className="h-5 w-5" />
              ) : (
                <Bookmark className="h-5 w-5" />
              )
            }
            title={
              submittedSearchKwRef.current || mediaFilter
                ? activeTab === 'history'
                  ? copy('未找到匹配的历史记录', '找不到符合的歷史記錄', 'No matching history')
                  : copy('未找到匹配的素材', '找不到符合的素材', 'No matching assets')
                : activeTab === 'history'
                  ? copy('暂无生成历史记录', '尚無生成記錄', 'No generations yet')
                  : copy('暂无素材', '尚無素材', 'No assets yet')
            }
            className="py-10"
          />
        ) : (
          <div className="grid grid-cols-2 gap-2.5">
            {assets.map((ast) => {
              const checked = selectedAssetIds.includes(ast.id);
              const description = assetDescription(ast, aliasCounts.get(ast.url));
              const descriptionId = 'asset-info-' + ast.id;
              const action = multiSelectMode ? copy('选择素材', '選取素材', 'Select asset') : insertLabel;
              const hint = !multiSelectMode && !canEditActiveCanvas ? readOnlyLabel
                : multiSelectMode && ast.can_delete === false
                  ? copy('团队共享 · 仅创建者可删除', '團隊共用 · 僅建立者可刪除', 'Team asset · only its creator can delete it')
                  : action;
              const AssetModIcon = MODALITY_ASSET_ICON[ast.media_type] || ImageIcon;
              return (
                <div
                  key={ast.id}
                  className={`group relative flex flex-col overflow-hidden rounded-[10px] border bg-panel text-left transition-colors ${
                    checked
                      ? 'border-accent ring-2 ring-accent-ring cursor-pointer'
                      : 'border-line hover:border-line-strong cursor-pointer'
                  }`}
                >
                  <button
                    type="button"
                    aria-label={action + ' · ' + ast.title}
                    aria-describedby={descriptionId}
                    aria-pressed={multiSelectMode ? checked : undefined}
                    disabled={!multiSelectMode && !canEditActiveCanvas}
                    title={hint + ' · ' + description}
                    className="absolute inset-0 z-10 rounded-[inherit] focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-accent disabled:cursor-not-allowed"
                    onClick={() => {
                      if (multiSelectMode) {
                        setSelectedAssetIds((prev) =>
                          prev.includes(ast.id)
                            ? prev.filter((x) => x !== ast.id)
                            : [...prev, ast.id],
                        );
                      } else {
                        insertAssetOntoCanvas(ast);
                      }
                    }}
                  />
                  {ast.media_type === 'image' || ast.media_type === 'video' ? (
                    <MediaThumbPreview
                      url={
                        ast.media_type === 'video'
                          ? ast.url || ast.thumbnail_url || ''
                          : ast.thumbnail_url || ast.url
                      }
                      poster={ast.thumbnail_url || undefined}
                      modality={ast.media_type}
                      alt={ast.title}
                      className="h-24 w-full object-cover"
                    />
                  ) : (
                    <div className="flex h-24 flex-col items-center justify-center gap-1.5 bg-control/60 px-2.5 text-center text-[11px] text-fg-muted">
                      {ast.media_type === 'audio' ? (
                        <Music className="h-4 w-4 text-fg-faint" />
                      ) : (
                        <FileText className="h-4 w-4 text-fg-faint" />
                      )}
                      <span className="line-clamp-2">
                        {ast.text ? ast.text.slice(0, 48) : ast.media_type.toUpperCase()}
                      </span>
                    </div>
                  )}

                  {multiSelectMode && (
                    <span
                      className={`pointer-events-none absolute top-2 left-2 inline-flex h-5 w-5 items-center justify-center rounded-full border shadow-lm-sm transition-colors ${
                        checked
                          ? 'border-accent bg-accent text-accent-fg'
                          : 'border-white/75 bg-black/38 text-transparent backdrop-blur-xs'
                      }`}
                    >
                      <Check className="h-3 w-3" strokeWidth={2.6} />
                    </span>
                  )}

                  <div className="flex items-center gap-1.5 px-2.5 py-2">
                    <AssetModIcon
                      className="h-3 w-3 shrink-0 text-fg-faint"
                      strokeWidth={1.75}
                    />
                    <span className="min-w-0 flex-1 truncate text-[12px] font-medium text-fg">
                      {ast.title}
                      <small id={descriptionId} className="block truncate text-[10px] font-normal text-fg-muted">
                        {description}
                      </small>
                    </span>
                    {ast.canvas_id === activeCanvasId && ast.source_node_id && <button type="button"
                      className="relative z-20 shrink-0 text-[11px] text-accent" title="定位画布上的来源节点"
                      onClick={e => {
                        e.stopPropagation();
                        const id = ast.source_node_id!;
                        if (!useCanvasStore.getState().nodes.some(n => n.id === id)) {
                          useRuntimeStore.getState().showToast('来源节点已移除，仍可使用素材副本', 'info');
                          return;
                        }
                        setAssetDrawerOpen(false);
                        useRuntimeStore.getState().requestViewportFocus({ nodeIds: [id], highlight: true, ts: Date.now() });
                      }}>来源</button>}
                  </div>

                  {activeTab === 'assets' && !multiSelectMode && (
                    <div
                      onClick={(e) => e.stopPropagation()}
                      className="absolute top-1.5 right-1.5 z-20 hidden items-center gap-0.5 rounded-[8px] border border-line-strong bg-elevated/92 p-0.5 text-fg shadow-lm-sm backdrop-blur-sm group-hover:flex group-focus-within:flex [@media(hover:none)]:flex"
                    >
                      <button
                        type="button"
                        title="创建副本"
                        onClick={() => {
                          void duplicateAssetApi(ast.id)
                            .then(() => reloadCurrentTab())
                            .catch((err) => {
                              useRuntimeStore
                                .getState()
                                .showToast(
                                  err instanceof Error ? err.message : '创建副本失败',
                                  'warning',
                                );
                            });
                        }}
                        className="rounded-[6px] p-1 text-fg-muted hover:bg-hover hover:text-fg cursor-pointer"
                      >
                        <Copy className="h-3 w-3" />
                      </button>
                      {spaceScope === 'personal' && (
                        <button
                          type="button"
                          disabled={!effectiveTeamId}
                          title={
                            !effectiveTeamId
                              ? '加入或创建团队后可转移至团队素材库'
                              : '转移至团队素材库'
                          }
                          onClick={() =>
                            setPendingLibraryAction({
                              kind: 'move_asset_team',
                              id: ast.id,
                              name: ast.title || '未命名素材',
                            })
                          }
                          className="rounded-[6px] p-1 text-fg-muted hover:bg-hover hover:text-fg disabled:pointer-events-none disabled:opacity-40 cursor-pointer"
                        >
                          <Users className="h-3 w-3" />
                        </button>
                      )}
                      {ast.can_delete !== false && (
                        <button
                          type="button"
                          title="删除素材"
                          onClick={() =>
                            setPendingLibraryAction({
                              kind: 'asset',
                              id: ast.id,
                              name: ast.title || '未命名素材',
                            })
                          }
                          className="rounded-[6px] p-1 text-danger hover:bg-danger/12 cursor-pointer"
                        >
                          <Trash2 className="h-3 w-3" />
                        </button>
                      )}
                    </div>
                  )}

                  {activeTab === 'history' && !multiSelectMode && ast.can_delete !== false && (
                    <div
                      onClick={(e) => e.stopPropagation()}
                      className="absolute top-1.5 right-1.5 z-20 hidden items-center gap-0.5 rounded-[8px] border border-line-strong bg-elevated/92 p-0.5 text-fg shadow-lm-sm backdrop-blur-sm group-hover:flex group-focus-within:flex [@media(hover:none)]:flex"
                    >
                      <button
                        type="button"
                        title="删除历史记录"
                        onClick={() =>
                          setPendingLibraryAction({
                            kind: 'history_item',
                            id: ast.id,
                            name: ast.title || '未命名记录',
                          })
                        }
                        className="rounded-[6px] p-1 text-danger hover:bg-danger/12 cursor-pointer"
                      >
                        <Trash2 className="h-3 w-3" />
                      </button>
                    </div>
                  )}
                </div>
              );
            })}
          </div>
        )}
      </div>

      {/* Unified Multi-Select Batch Action Footer across Assets / Templates / History */}
      {multiSelectMode && activeTab !== 'styles' && (
        <div className="mt-3 flex flex-wrap items-center justify-between gap-2 border-t border-line pt-2.5">
          <div className="flex min-w-0 items-center gap-1.5">
            <Button
              variant="ghost"
              size="sm"
              disabled={activeSelectableIds.length === 0}
              onClick={handleToggleSelectAll}
              className="px-2"
            >
              {allCurrentSelected ? '取消全选' : '全选'}
            </Button>
            <span className="truncate text-[12px] text-fg-muted tabular-nums">
              已选 {activeSelectedIds.length}
            </span>
          </div>

          <div className="flex shrink-0 items-center gap-1.5">
            {activeTab === 'templates' ? (
              <Button
                variant="danger"
                size="sm"
                loading={batchDeleting}
                disabled={selectedTemplateIds.length === 0}
                icon={<Trash2 className="h-3 w-3" />}
                onClick={() =>
                  setPendingLibraryAction({
                    kind: 'batch_templates',
                    ids: [...selectedTemplateIds],
                  })
                }
              >
                批量删除
              </Button>
            ) : activeTab === 'assets' ? (
              <>
                <Button
                  variant="secondary"
                  size="sm"
                  disabled={selectedAssetIds.length === 0}
                  icon={<Download className="h-3 w-3" />}
                  onClick={() => void handleBatchDownloadAssets()}
                  className="px-2.5"
                >
                  下载
                </Button>
                <Button
                  variant="secondary"
                  size="sm"
                  disabled={!canEditActiveCanvas || selectedAssetIds.length === 0}
                  title={
                    !canEditActiveCanvas
                      ? readOnlyLabel
                      : undefined
                  }
                  onClick={handleBatchApplyToCanvas}
                  className="px-2.5"
                >
                  {insertLabel}
                </Button>
                <Button
                  variant="danger"
                  size="sm"
                  loading={batchDeleting}
                  disabled={deletableSelectedAssetIds.length === 0}
                  title={
                    selectedAssetIds.length > 0 && deletableSelectedAssetIds.length === 0
                      ? '所选素材均由队友共享，仅创建者可删除'
                      : undefined
                  }
                  icon={<Trash2 className="h-3 w-3" />}
                  onClick={() =>
                    setPendingLibraryAction({
                      kind: 'batch_assets',
                      ids: [...deletableSelectedAssetIds],
                    })
                  }
                  className="px-2.5"
                >
                  删除
                </Button>
              </>
            ) : (
              <>
                <Button
                  variant="secondary"
                  size="sm"
                  disabled={selectedAssetIds.length === 0}
                  icon={<Download className="h-3 w-3" />}
                  onClick={() => void handleBatchDownloadAssets()}
                  className="px-2.5"
                >
                  下载
                </Button>
                <Button
                  variant="secondary"
                  size="sm"
                  disabled={!canEditActiveCanvas || selectedAssetIds.length === 0}
                  title={
                    !canEditActiveCanvas
                      ? readOnlyLabel
                      : undefined
                  }
                  onClick={handleBatchApplyToCanvas}
                  className="px-2.5"
                >
                  {insertLabel}
                </Button>
                <Button
                  variant="danger"
                  size="sm"
                  loading={batchDeleting}
                  disabled={deletableSelectedAssetIds.length === 0}
                  icon={<Trash2 className="h-3 w-3" />}
                  onClick={() =>
                    setPendingLibraryAction({
                      kind: 'batch_history',
                      ids: [...deletableSelectedAssetIds],
                    })
                  }
                  className="px-2.5"
                >
                  删除
                </Button>
              </>
            )}
          </div>
        </div>
      )}

      <ConfirmDialogModal
        open={Boolean(pendingLibraryAction)}
        danger={pendingLibraryAction?.kind !== 'move_asset_team'}
        confirmLabel={
          pendingLibraryAction?.kind === 'move_asset_team' ? '确认转移' : '确认删除'
        }
        title={confirmDialogTitle}
        description={confirmDialogDesc}
        onCancel={() => setPendingLibraryAction(null)}
        onConfirm={() => {
          const target = pendingLibraryAction;
          setPendingLibraryAction(null);
          if (!target) return;
          if (target.kind === 'move_asset_team') {
            if (!effectiveTeamId) {
              useRuntimeStore
                .getState()
                .showToast('当前尚未加入或创建团队，无法转移至团队素材库', 'warning');
              return;
            }
            void updateAssetApi(target.id, { space_type: 'team', teamId: effectiveTeamId })
              .then(() => {
                useRuntimeStore.getState().showToast('已转移至团队素材库', 'success');
                return reloadCurrentTab();
              })
              .catch((err) => {
                useRuntimeStore
                  .getState()
                  .showToast(
                    err instanceof Error ? err.message : '转移至团队素材库失败',
                    'warning',
                  );
              });
          } else if (target.kind === 'template') {
            void deleteTemplateApi(target.id)
              .then(() => reloadCurrentTab())
              .catch((err) => {
                useRuntimeStore
                  .getState()
                  .showToast(err instanceof Error ? err.message : '删除模板失败', 'warning');
              });
          } else if (target.kind === 'batch_templates') {
            setBatchDeleting(true);
            void batchDeleteTemplatesApi(target.ids)
              .then(async (res) => {
                setSelectedTemplateIds([]);
                setMultiSelectMode(false);
                showToast(`已删除 ${res.deleted_count} 个模板`, 'success');
                await reloadCurrentTab();
              })
              .catch((err) => {
                showToast(err instanceof Error ? err.message : '批量删除模板失败', 'warning');
              })
              .finally(() => {
                setBatchDeleting(false);
              });
          } else if (target.kind === 'style_card') {
            void deleteStyleCardApi(target.id)
              .then(() => {
                knownStyleCardsRef.current.delete(target.id);
                setKnownStylesVersion((v) => v + 1);
                invalidateStyleMentionCache();
                useRuntimeStore.getState().bumpLibraryRefresh('styles');
                removeComposerStyleRef(target.id);
                showToast(`已删除风格卡「${target.name}」`, 'success');
                return reloadCurrentTab(undefined, { silent: true });
              })
              .catch((err) => {
                if (isAbortError(err)) return;
                showToast(
                  err instanceof Error ? err.message : '删除风格卡失败',
                  'warning',
                );
              });
          } else if (target.kind === 'asset_folder') {
            void deleteAssetFolderApi(
              target.id,
              spaceScope,
              spaceScope === 'team' ? effectiveTeamId || null : null,
            )
              .then((res) => {
                setFolders(res);
                if (activeFolder === target.id) {
                  setActiveFolder(null);
                } else {
                  void reloadCurrentTab();
                }
              })
              .catch((err) => {
                useRuntimeStore
                  .getState()
                  .showToast(err instanceof Error ? err.message : '删除目录失败', 'warning');
              });
          } else if (target.kind === 'history_item') {
            void deleteAssetApi(target.id, 'history')
              .then(() => reloadCurrentTab())
              .catch((err) => {
                useRuntimeStore
                  .getState()
                  .showToast(err instanceof Error ? err.message : '删除历史记录失败', 'warning');
              });
          } else if (target.kind === 'batch_assets' || target.kind === 'batch_history') {
            const scope = target.kind === 'batch_history' ? 'history' : 'library';
            setBatchDeleting(true);
            void batchDeleteAssetsApi(target.ids, scope)
              .then(async (res) => {
                setSelectedAssetIds([]);
                setMultiSelectMode(false);
                showToast(
                  scope === 'history'
                    ? `已删除 ${res.deleted_count} 条生成历史`
                    : `已删除 ${res.deleted_count} 项素材`,
                  'success',
                );
                await reloadCurrentTab();
              })
              .catch((err) => {
                showToast(err instanceof Error ? err.message : '批量删除失败', 'warning');
              })
              .finally(() => {
                setBatchDeleting(false);
              });
          } else if (target.kind === 'asset') {
            void deleteAssetApi(target.id, 'library')
              .then(() => reloadCurrentTab())
              .catch((err) => {
                useRuntimeStore
                  .getState()
                  .showToast(err instanceof Error ? err.message : '删除素材失败', 'warning');
              });
          }
        }}
      />

      <StyleCardEditorModal
        open={styleEditorState.open}
        mode={styleEditorState.mode}
        initialCard={styleEditorState.card}
        onClose={() =>
          setStyleEditorState((prev) => ({ ...prev, open: false }))
        }
        onSaved={(saved) => {
          knownStyleCardsRef.current.set(saved.style_id, saved);
          setKnownStylesVersion((v) => v + 1);
          invalidateStyleMentionCache();
          if (
            useRuntimeStore
              .getState()
              .composerStyleRefs.some((r) => r.style_id === saved.style_id)
          ) {
            attachComposerStyleRef({
              style_id: saved.style_id,
              title: saved.title,
              kind: saved.kind,
              space_type: saved.space_type,
              default_ratio: saved.default_ratio ?? null,
            });
          }
          void reloadCurrentTab(undefined, { silent: true });
        }}
      />
    </div>,
    document.body,
  );
}
