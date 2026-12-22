import { useEffect, useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import {
  AlertTriangle,
  AtSign,
  AudioLines,
  Check,
  ExternalLink,
  FolderOpen,
  ImagePlus,
  Layers,
  Lock,
  Mic,
  Pause,
  Pencil,
  Play,
  Plus,
  Sparkles,
  Star,
  Trash2,
  Upload,
  UserRound,
  Volume2,
  X,
} from 'lucide-react';
import { uploadAssetFile } from '@/api';
import {
  enrollVoiceCloneApi,
  listVoiceClonesApi,
  VoiceCloneOverwriteConfirmError,
  type VoiceCloneOverwriteInfo,
  type VoiceCloneRecord,
} from '@/api/voiceClones';
import { ConfirmDialogModal } from '@/components/common/ConfirmDialogModal';
import {
  Badge,
  Button,
  Chip,
  EmptyState,
  HelpTip,
  IconButton,
  Input,
  SegmentedControl,
  Skeleton,
  Textarea,
  Tooltip,
} from '@/components/ui';
import {
  ALL_AUDIO_VOICE_OPTIONS,
  AUDIO_MODELS,
  AUDIO_VOICE_OPTIONS,
  getShortNodeModelLabel,
  getVoicePresetProvider,
  isVolcengineIcl20Model,
  MINIMAX_AUDIO_VOICE_OPTIONS,
  resolveCanonicalNodeModel,
} from '@/config/models';
import { useEscapeLayer } from '@/hooks/useEscapeLayer';
import { usePresence } from '@/hooks/usePresence';
import { LAYERS } from '@/lib/layers';
import { resolveActiveCanvasUploadSpace } from '@/lib/canvasUpload';
import { validateMediaUploadFile } from '@/lib/mediaTools';
import { useAudioPlaybackStore } from '@/store/useAudioPlaybackStore';
import { useCanvasStore } from '@/store/useCanvasStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import type { CharacterCardItem, LumenMediaNode, LumenNode } from '@/types/canvas';

const EMPTY_NODES: LumenNode[] = [];

const ROLE_TAG_PRESETS = ['主角', '配角', '场景锚点', '反派', '品牌IP'] as const;
const MAX_CHARACTER_REF_IMAGES = 6;
const ARK_AVATAR_LIBRARY_URL =
  'https://ark.volcengine.com/region:cn-beijing/experience/gen_video?model=doubao-seedance-2-0-260128';
const ARK_ASSET_ID_RE = /^asset:\/\/[^\s"'<>]{2,240}$/;
const VOICE_CLONE_MODELS = AUDIO_MODELS.filter((m) => m.isVoiceClone);
const DEFAULT_VOICE_CLONE_MODEL =
  VOICE_CLONE_MODELS[0]?.id ?? 'dashscope:cosyvoice-v3-flash';

type CardScopeTab = 'project' | 'canvas';

interface DraftCardForm {
  id: string;
  name: string;
  aliasesText: string;
  role_tag: string;
  description: string;
  reference_image_urls: string[];
  avatar_url: string | null;
  voice_id: string | null;
  voice_clone_id: string | null;
  voice_model_spec: string | null;
  voice_reference_audio_url: string | null;
  ark_asset_id: string;
  negative_prompt: string;
}

function parseAliasesInput(raw: string, primaryName?: string): string[] {
  const primaryNorm = (primaryName || '')
    .replace(/\s+/g, ' ')
    .trim()
    .replace(/^@+/, '')
    .trim()
    .slice(0, 48)
    .toLowerCase();
  const tokens = raw
    .split(/[,，、;；/|]+/)
    .map((s) => s.replace(/\s+/g, ' ').trim().replace(/^@+/, '').trim().slice(0, 48))
    .filter(Boolean);
  const seen = new Set<string>();
  const out: string[] = [];
  for (const tok of tokens) {
    const lower = tok.toLowerCase();
    if ((primaryNorm && lower === primaryNorm) || seen.has(lower)) continue;
    seen.add(lower);
    out.push(tok);
    if (out.length >= 12) break;
  }
  return out;
}

function formatAliasesInput(aliases?: string[]): string {
  if (!Array.isArray(aliases) || aliases.length === 0) return '';
  return aliases
    .map((a) => (a || '').trim().replace(/^@+/, ''))
    .filter(Boolean)
    .join('、');
}

function normalizeArkAssetIdInput(raw: string): string | null {
  const trimmed = raw.trim();
  if (!trimmed) return null;
  if (/^asset-[A-Za-z0-9._-]+$/i.test(trimmed)) {
    return `asset://${trimmed}`;
  }
  return trimmed;
}

function makeCharId(): string {
  return `char_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 7)}`;
}

function emptyDraftForm(): DraftCardForm {
  return {
    id: makeCharId(),
    name: '',
    aliasesText: '',
    role_tag: '主角',
    description: '',
    reference_image_urls: [],
    avatar_url: null,
    voice_id: null,
    voice_clone_id: null,
    voice_model_spec: null,
    voice_reference_audio_url: null,
    ark_asset_id: '',
    negative_prompt: '',
  };
}

function cardToDraft(card: CharacterCardItem): DraftCardForm {
  return {
    id: card.id,
    name: card.name || '',
    aliasesText: formatAliasesInput(card.aliases),
    role_tag: card.role_tag || '主角',
    description: card.description || '',
    reference_image_urls: [...(card.reference_image_urls ?? [])],
    avatar_url: card.avatar_url ?? card.reference_image_urls?.[0] ?? null,
    voice_id: card.voice_clone_id ? null : (card.voice_id ?? null),
    voice_clone_id: card.voice_clone_id ?? null,
    voice_model_spec: card.voice_model_spec ?? null,
    voice_reference_audio_url: card.voice_reference_audio_url ?? null,
    ark_asset_id: card.ark_asset_id ?? '',
    negative_prompt: card.negative_prompt || '',
  };
}

function normalizeCharacterName(raw: string): string {
  return raw.trim().replace(/^@+/, '').trim().replace(/\s+/g, ' ').slice(0, 48);
}

function draftFingerprint(d: DraftCardForm): string {
  const cleanName = normalizeCharacterName(d.name);
  const aliases = parseAliasesInput(d.aliasesText, cleanName);
  const avatar = d.avatar_url || d.reference_image_urls[0] || null;
  return JSON.stringify({
    name: cleanName,
    aliases,
    role_tag: d.role_tag.trim() || '主角',
    description: d.description.trim(),
    reference_image_urls: d.reference_image_urls,
    avatar_url: avatar,
    voice_id: d.voice_id || null,
    voice_clone_id: d.voice_clone_id || null,
    voice_model_spec: d.voice_model_spec || null,
    voice_reference_audio_url: d.voice_reference_audio_url || null,
    ark_asset_id: normalizeArkAssetIdInput(d.ark_asset_id) ?? null,
    negative_prompt: d.negative_prompt.trim(),
  });
}

function cleanAutoNodeTitle(raw?: string): string {
  if (!raw) return '';
  const trimmed = normalizeCharacterName(raw);
  if (
    !trimmed ||
    /^(Image|图片|图像|未命名|本地上传)(\s+\d+)?$/i.test(trimmed) ||
    /\.(png|jpe?g|webp|gif)$/i.test(trimmed)
  ) {
    return '';
  }
  return trimmed;
}

export function CharacterCardsModal() {
  const open = useRuntimeStore((s) => s.characterModalOpen);
  const draftFromNodeId = useRuntimeStore((s) => s.characterModalDraftFromNodeId);
  const openCharacterModal = useRuntimeStore((s) => s.openCharacterModal);
  const insertTextIntoComposer = useRuntimeStore((s) => s.insertTextIntoComposer);
  const showToast = useRuntimeStore((s) => s.showToast);

  const activeCanvasId = useCanvasStore((s) => s.activeCanvasId);
  const activeFolderId = useCanvasStore((s) => s.activeFolderId);
  const activeFolderName = useCanvasStore((s) => s.activeFolderName);
  const canEditActiveCanvas = useCanvasStore((s) => s.canEditActiveCanvas);
  const activeFolderCanEdit = useCanvasStore((s) => s.activeFolderCanEdit);
  const activeCanvasTitle = useCanvasStore(
    (s) => s.canvases.find((c) => c.id === s.activeCanvasId)?.title || '当前画布',
  );
  const folderCards = useCanvasStore((s) => s.folderCharacterCards);
  const canvasCards = useCanvasStore((s) => s.canvasCharacterCards);
  const loadFolderCharacterCards = useCanvasStore((s) => s.loadFolderCharacterCards);
  const saveFolderCharacterCards = useCanvasStore((s) => s.saveFolderCharacterCards);
  const loadCanvasCharacterCards = useCanvasStore((s) => s.loadCanvasCharacterCards);
  const saveCanvasCharacterCards = useCanvasStore((s) => s.saveCanvasCharacterCards);
  const nodes = useCanvasStore((s) => (open ? s.nodes : EMPTY_NODES));

  const presence = usePresence(open, 200);

  const [scope, setScope] = useState<CardScopeTab>(() =>
    activeFolderId ? 'project' : 'canvas',
  );
  const [loading, setLoading] = useState(false);
  const [saving, setSaving] = useState(false);
  const [uploadingRef, setUploadingRef] = useState(false);
  const [canvasPickerOpen, setCanvasPickerOpen] = useState(false);
  const [formError, setFormError] = useState('');

  // Voice cloning state & audition
  const [voiceClones, setVoiceClones] = useState<VoiceCloneRecord[]>([]);
  const [quickCloneOpen, setQuickCloneOpen] = useState(false);
  const [quickCloneNodeId, setQuickCloneNodeId] = useState('');
  const [quickCloneName, setQuickCloneName] = useState('');
  const [quickCloneModel, setQuickCloneModel] = useState(DEFAULT_VOICE_CLONE_MODEL);
  const [quickCloneSpeakerId, setQuickCloneSpeakerId] = useState('');
  const [quickCloneOverwriteInfo, setQuickCloneOverwriteInfo] =
    useState<VoiceCloneOverwriteInfo | null>(null);
  const [quickCloning, setQuickCloning] = useState(false);
  const [quickCloneError, setQuickCloneError] = useState('');
  const [auditionPlayingUrl, setAuditionPlayingUrl] = useState<string | null>(null);
  const auditionAudioRef = useRef<HTMLAudioElement | null>(null);

  // null = closed/browsing; 'new' or card.id = editing in right pane
  const [editingKey, setEditingKey] = useState<string | null>(null);
  const [draft, setDraft] = useState<DraftCardForm>(emptyDraftForm);
  const [pendingDeleteCard, setPendingDeleteCard] = useState<CharacterCardItem | null>(null);
  const [pendingDiscardAction, setPendingDiscardAction] = useState<(() => void) | null>(null);

  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const backdropPointerDownRef = useRef(false);
  const draftBaselineRef = useRef<string>('');
  const draftRef = useRef<DraftCardForm>(draft);
  draftRef.current = draft;
  const editingKeyRef = useRef<string | null>(editingKey);
  editingKeyRef.current = editingKey;
  const scopeRef = useRef<CardScopeTab>(scope);
  scopeRef.current = scope;
  const openRef = useRef(open);
  openRef.current = open;
  const permissionsRef = useRef({ activeFolderCanEdit, canEditActiveCanvas });
  permissionsRef.current = { activeFolderCanEdit, canEditActiveCanvas };

  const canEditProject = Boolean(activeFolderId) && activeFolderCanEdit;
  const canEditCanvas = canEditActiveCanvas;
  const canEditCurrentTab = scope === 'project' ? canEditProject : canEditCanvas;
  const currentCards = scope === 'project' ? folderCards : canvasCards;
  const persistedEditingCard =
    editingKey && editingKey !== 'new'
      ? (currentCards.find((c) => c.id === editingKey) ?? null)
      : null;

  const isEditingDirty = Boolean(
    editingKey &&
      canEditCurrentTab &&
      draftBaselineRef.current &&
      draftFingerprint(draft) !== draftBaselineRef.current,
  );
  const isEditingDirtyRef = useRef(isEditingDirty);
  isEditingDirtyRef.current = isEditingDirty;

  const parsedAliases = useMemo(
    () => parseAliasesInput(draft.aliasesText, normalizeCharacterName(draft.name)),
    [draft.aliasesText, draft.name],
  );

  const guardUnsavedChanges = (action: () => void) => {
    if (isEditingDirtyRef.current) {
      setPendingDiscardAction(() => action);
      return;
    }
    action();
  };

  const canvasImageNodes = useMemo(
    () =>
      nodes.filter(
        (n): n is LumenMediaNode =>
          n.type === 'mediaNode' &&
          !n.hidden &&
          n.data.modality === 'image' &&
          Boolean(n.data.output?.url || n.data.output?.thumbnail_url),
      ),
    [nodes],
  );

  const canvasAudioNodes = useMemo(
    () =>
      nodes.filter(
        (n): n is LumenMediaNode =>
          n.type === 'mediaNode' &&
          !n.hidden &&
          n.data.modality === 'audio' &&
          Boolean(n.data.output?.url),
      ),
    [nodes],
  );

  const stopAudition = () => {
    const el = auditionAudioRef.current;
    if (el) {
      el.pause();
      el.currentTime = 0;
    }
    setAuditionPlayingUrl(null);
  };

  const toggleAuditionUrl = (url: string | null | undefined) => {
    const cleanUrl = (url || '').trim();
    if (!cleanUrl) return;
    if (auditionPlayingUrl === cleanUrl) {
      stopAudition();
      return;
    }
    if (!auditionAudioRef.current) {
      const a = new Audio();
      a.onended = () => setAuditionPlayingUrl(null);
      a.onerror = () => setAuditionPlayingUrl(null);
      auditionAudioRef.current = a;
    }
    const el = auditionAudioRef.current;
    el.pause();
    el.src = cleanUrl;
    el.currentTime = 0;
    useAudioPlaybackStore.getState().stop();
    setAuditionPlayingUrl(cleanUrl);
    void el.play().catch(() => setAuditionPlayingUrl(null));
  };

  useEffect(() => {
    return () => {
      const el = auditionAudioRef.current;
      if (el) {
        el.pause();
        el.removeAttribute('src');
        auditionAudioRef.current = null;
      }
    };
  }, []);

  useEscapeLayer(
    open,
    () => {
      if (saving || quickCloning || pendingDeleteCard || pendingDiscardAction) return true;
      if (canvasPickerOpen) {
        setCanvasPickerOpen(false);
        return true;
      }
      guardUnsavedChanges(() => openCharacterModal(false));
      return true;
    },
    LAYERS.CHARACTER_MODAL,
  );

  // Sync fresh cards & optional prefill from ImageMediaNode when modal opens
  useEffect(() => {
    if (!open) {
      backdropPointerDownRef.current = false;
      setPendingDiscardAction(null);
      setQuickCloneOpen(false);
      stopAudition();
      return;
    }
    setFormError('');
    setCanvasPickerOpen(false);
    setQuickCloneOpen(false);
    setQuickCloneError('');
    setPendingDeleteCard(null);
    setPendingDiscardAction(null);

    const {
      activeFolderCanEdit: latestFolderCanEdit,
      canEditActiveCanvas: latestCanvasCanEdit,
    } = permissionsRef.current;
    const storeSnap = useCanvasStore.getState();
    const shouldAutoSwitchToCanvas =
      Boolean(activeFolderId) &&
      storeSnap.folderCharacterCards.length === 0 &&
      storeSnap.canvasCharacterCards.length > 0;
    const preferredScope: CardScopeTab = activeFolderId
      ? shouldAutoSwitchToCanvas
        ? 'canvas'
        : latestFolderCanEdit
          ? 'project'
          : latestCanvasCanEdit
            ? 'canvas'
            : 'project'
      : 'canvas';
    setScope(preferredScope);

    if (draftFromNodeId) {
      const srcNode = useCanvasStore
        .getState()
        .nodes.find(
          (n): n is LumenMediaNode =>
            n.id === draftFromNodeId && n.type === 'mediaNode' && n.data.modality === 'image',
        );
      const imgUrl = srcNode?.data.output?.url || srcNode?.data.output?.thumbnail_url || '';
      const rawPrompt = (srcNode?.data.prompt || '').trim();
      const cleanDesc = /^(本地上传|拖入上传|粘贴上传|上传素材):/.test(rawPrompt)
        ? ''
        : rawPrompt;
      const prefillDraft: DraftCardForm = {
        id: makeCharId(),
        name: cleanAutoNodeTitle(srcNode?.data.title),
        aliasesText: '',
        role_tag: '主角',
        description: cleanDesc,
        reference_image_urls: imgUrl ? [imgUrl] : [],
        avatar_url: imgUrl || null,
        voice_id: null,
        voice_clone_id: null,
        voice_model_spec: null,
        voice_reference_audio_url: null,
        ark_asset_id: '',
        negative_prompt: '',
      };
      draftBaselineRef.current = draftFingerprint(prefillDraft);
      setEditingKey('new');
      setDraft(prefillDraft);
    } else {
      draftBaselineRef.current = '';
      setEditingKey(null);
      setDraft(emptyDraftForm());
    }

    let cancelled = false;
    setLoading(true);
    Promise.allSettled([
      activeFolderId ? loadFolderCharacterCards(activeFolderId) : Promise.resolve([]),
      activeCanvasId ? loadCanvasCharacterCards(activeCanvasId) : Promise.resolve([]),
      listVoiceClonesApi().then((list) => {
        if (!cancelled) {
          setVoiceClones(list.filter((r) => r.status !== 'deleted'));
        }
      }),
    ]).finally(() => {
      if (cancelled) return;
      if (
        activeFolderId &&
        scopeRef.current === 'project' &&
        editingKeyRef.current === null
      ) {
        const latestSnap = useCanvasStore.getState();
        if (
          latestSnap.folderCharacterCards.length === 0 &&
          latestSnap.canvasCharacterCards.length > 0
        ) {
          setScope('canvas');
        }
      }
      setLoading(false);
    });
    return () => {
      cancelled = true;
    };
  }, [
    open,
    draftFromNodeId,
    activeFolderId,
    activeCanvasId,
    loadFolderCharacterCards,
    loadCanvasCharacterCards,
  ]);

  // SSE safety: sync clean drafts with server updates, and close editor if the open card was deleted externally
  useEffect(() => {
    if (!open || !editingKey || editingKey === 'new' || loading || saving) return;
    if (!persistedEditingCard) {
      draftBaselineRef.current = '';
      setEditingKey(null);
      setFormError('');
      showToast('当前查看的角色卡已被删除', 'info');
      return;
    }
    const serverDraft = cardToDraft(persistedEditingCard);
    const serverFp = draftFingerprint(serverDraft);
    const currentFp = draftFingerprint(draftRef.current);
    const isLocallyDirty =
      Boolean(draftBaselineRef.current) && currentFp !== draftBaselineRef.current;
    if (!isLocallyDirty && serverFp !== draftBaselineRef.current) {
      draftBaselineRef.current = serverFp;
      setDraft(serverDraft);
    }
  }, [open, editingKey, persistedEditingCard, loading, saving, showToast]);

  // Auto-close delete confirmation dialog if the target card disappeared via SSE
  useEffect(() => {
    if (!open || !pendingDeleteCard || saving) return;
    if (!currentCards.some((c) => c.id === pendingDeleteCard.id)) {
      setPendingDeleteCard(null);
    }
  }, [open, pendingDeleteCard, currentCards, saving]);

  useEffect(() => {
    setUploadingRef(false);
    setQuickCloneOpen(false);
    setQuickCloneError('');
    stopAudition();
  }, [open, editingKey, draft.id]);

  if (!presence.mounted || typeof document === 'undefined') return null;

  const handleStartNew = () => {
    if (!canEditCurrentTab) return;
    if (editingKey === 'new' && !isEditingDirty) return;
    guardUnsavedChanges(() => {
      setFormError('');
      setCanvasPickerOpen(false);
      const blank = emptyDraftForm();
      draftBaselineRef.current = draftFingerprint(blank);
      setEditingKey('new');
      setDraft(blank);
    });
  };

  const handleStartEdit = (card: CharacterCardItem) => {
    if (editingKey === card.id) return;
    guardUnsavedChanges(() => {
      setFormError('');
      setCanvasPickerOpen(false);
      const nextDraft = cardToDraft(card);
      draftBaselineRef.current = draftFingerprint(nextDraft);
      setEditingKey(card.id);
      setDraft(nextDraft);
    });
  };

  const handleDeleteCard = async (card: CharacterCardItem) => {
    if (!canEditCurrentTab || saving) return;
    setSaving(true);
    setFormError('');
    try {
      const nextList = currentCards.filter((c) => c.id !== card.id);
      if (scope === 'project' && activeFolderId) {
        await saveFolderCharacterCards(activeFolderId, nextList);
      } else {
        await saveCanvasCharacterCards(nextList, activeCanvasId);
      }
      if (editingKey === card.id) {
        draftBaselineRef.current = '';
        setEditingKey(null);
      }
      setPendingDeleteCard(null);
      showToast(`已删除角色卡「@${card.name}」`, 'info');
    } catch (err) {
      const msg = err instanceof Error ? err.message : '删除角色卡失败';
      setFormError(msg);
      showToast(msg, 'warning');
    } finally {
      setSaving(false);
    }
  };

  const handleUploadLocalRef = async (file: File | undefined) => {
    if (!file || !canEditCurrentTab) return;
    if (draftRef.current.reference_image_urls.length >= MAX_CHARACTER_REF_IMAGES) {
      setFormError(`每个角色卡最多绑定 ${MAX_CHARACTER_REF_IMAGES} 张参考图，请先移除已有参考图`);
      return;
    }
    const check = validateMediaUploadFile(file);
    if (!check.ok || check.modality !== 'image') {
      setFormError(check.error || '请上传 PNG / JPG / WEBP 图片');
      return;
    }
    const originEditingKey = editingKeyRef.current;
    const originDraftId = draftRef.current.id;
    setUploadingRef(true);
    setFormError('');
    try {
      const uploaded = await uploadAssetFile(file, resolveActiveCanvasUploadSpace());
      if (
        !openRef.current ||
        editingKeyRef.current !== originEditingKey ||
        draftRef.current.id !== originDraftId
      ) {
        return;
      }
      setDraft((prev) => {
        if (prev.id !== originDraftId) {
          return prev;
        }
        if (prev.reference_image_urls.includes(uploaded.url)) {
          return prev;
        }
        if (prev.reference_image_urls.length >= MAX_CHARACTER_REF_IMAGES) {
          return prev;
        }
        const nextRefs = [...prev.reference_image_urls, uploaded.url];
        return {
          ...prev,
          reference_image_urls: nextRefs,
          avatar_url: prev.avatar_url || uploaded.url,
        };
      });
    } catch (err) {
      if (
        openRef.current &&
        editingKeyRef.current === originEditingKey &&
        draftRef.current.id === originDraftId
      ) {
        setFormError(err instanceof Error ? err.message : '上传参考图失败');
      }
    } finally {
      if (
        editingKeyRef.current === originEditingKey &&
        draftRef.current.id === originDraftId
      ) {
        setUploadingRef(false);
      }
    }
  };

  const handleToggleCanvasImageUrl = (url: string) => {
    if (!url || !canEditCurrentTab) return;
    const currentlyExists = draftRef.current.reference_image_urls.includes(url);
    if (!currentlyExists && draftRef.current.reference_image_urls.length >= MAX_CHARACTER_REF_IMAGES) {
      setFormError(`每个角色卡最多绑定 ${MAX_CHARACTER_REF_IMAGES} 张参考图，请先移除已有参考图`);
      return;
    }
    setFormError('');
    setDraft((prev) => {
      const exists = prev.reference_image_urls.includes(url);
      if (!exists && prev.reference_image_urls.length >= MAX_CHARACTER_REF_IMAGES) {
        return prev;
      }
      const nextRefs = exists
        ? prev.reference_image_urls.filter((u) => u !== url)
        : [...prev.reference_image_urls, url];
      const nextAvatar =
        prev.avatar_url === url ? (nextRefs[0] ?? null) : (prev.avatar_url ?? nextRefs[0] ?? null);
      return {
        ...prev,
        reference_image_urls: nextRefs,
        avatar_url: nextAvatar,
      };
    });
  };

  const saveDraftInternal = async (opts?: {
    silentToast?: boolean;
  }): Promise<CharacterCardItem | null> => {
    if (!canEditCurrentTab || saving) return null;
    const cleanName = normalizeCharacterName(draft.name);
    if (!cleanName) {
      setFormError('请填写角色名称（例如：林夏）');
      return null;
    }
    const duplicate = currentCards.some(
      (c) => c.id !== draft.id && c.name.trim().toLowerCase() === cleanName.toLowerCase(),
    );
    if (duplicate) {
      setFormError(`当前列表已存在同名角色「@${cleanName}」`);
      return null;
    }

    const normalizedArkAssetId = normalizeArkAssetIdInput(draft.ark_asset_id);
    if (normalizedArkAssetId && !ARK_ASSET_ID_RE.test(normalizedArkAssetId)) {
      setFormError('火山方舟人像 Asset ID 格式应为 asset://asset-...（例如 asset://asset-2026...）');
      return null;
    }

    const nowIso = new Date().toISOString();
    const existing = currentCards.find((c) => c.id === draft.id);
    const parsedAliases = parseAliasesInput(draft.aliasesText, cleanName);
    const nextItem: CharacterCardItem = {
      id: draft.id || makeCharId(),
      name: cleanName,
      ...(parsedAliases.length > 0 ? { aliases: parsedAliases } : {}),
      role_tag: draft.role_tag.trim() || '主角',
      description: draft.description.trim(),
      reference_image_urls: draft.reference_image_urls,
      ...(existing?.source_node_ids ? { source_node_ids: existing.source_node_ids } : {}),
      avatar_url: draft.avatar_url || draft.reference_image_urls[0] || null,
      voice_id: draft.voice_clone_id ? null : draft.voice_id || null,
      voice_clone_id: draft.voice_clone_id || null,
      voice_model_spec: draft.voice_model_spec || null,
      voice_reference_audio_url: draft.voice_reference_audio_url || null,
      ark_asset_id: normalizedArkAssetId,
      negative_prompt: draft.negative_prompt.trim() || undefined,
      created_at: existing?.created_at || nowIso,
      updated_at: nowIso,
    };

    const nextList: CharacterCardItem[] = existing
      ? currentCards.map((c) => (c.id === nextItem.id ? nextItem : c))
      : [...currentCards, nextItem];

    setSaving(true);
    setFormError('');
    try {
      if (scope === 'project' && activeFolderId) {
        await saveFolderCharacterCards(activeFolderId, nextList);
      } else {
        await saveCanvasCharacterCards(nextList, activeCanvasId);
      }
      draftBaselineRef.current = '';
      setEditingKey(null);
      if (!opts?.silentToast) {
        showToast(
          existing
            ? `已更新角色资产卡「@${cleanName}」`
            : `已创建角色资产卡「@${cleanName}」，输入 @${cleanName} 即可一键锁定一致性`,
          'success',
        );
      }
      return nextItem;
    } catch (err) {
      const msg = err instanceof Error ? err.message : '保存角色资产卡失败';
      setFormError(msg);
      return null;
    } finally {
      setSaving(false);
    }
  };

  const handleSaveDraft = async () => {
    await saveDraftInternal();
  };

  const persistedOrDraftName = normalizeCharacterName(
    canEditCurrentTab && isEditingDirty
      ? draft.name.trim() || persistedEditingCard?.name || ''
      : persistedEditingCard?.name || draft.name.trim(),
  );

  const handleInsertToChat = (card: CharacterCardItem) => {
    if (!canEditActiveCanvas) {
      showToast('当前画布为只读浏览模式', 'warning');
      return;
    }
    insertTextIntoComposer(`@${card.name}`);
    openCharacterModal(false);
    showToast(`已将 @${card.name} 插入对话输入框`, 'success');
  };

  const handleInsertEditingCardToChat = async () => {
    if (!canEditActiveCanvas) {
      showToast('当前画布为只读浏览模式', 'warning');
      return;
    }
    if (saving || uploadingRef) return;
    if (canEditCurrentTab && isEditingDirty) {
      const saved = await saveDraftInternal({ silentToast: true });
      if (!saved) return;
      handleInsertToChat(saved);
      return;
    }
    const targetName = normalizeCharacterName(persistedEditingCard?.name || draft.name);
    if (!targetName) return;
    handleInsertToChat(
      persistedEditingCard ?? {
        id: draft.id,
        name: targetName,
        description: draft.description,
        reference_image_urls: draft.reference_image_urls,
      },
    );
  };

  const handleQuickCloneFromCanvasAudio = async (confirmOverwrite = false) => {
    if (!canEditCurrentTab || quickCloning) return;
    const srcNode = canvasAudioNodes.find((n) => n.id === quickCloneNodeId);
    if (!srcNode || !srcNode.data.output?.url) {
      setQuickCloneError('请先选择一个包含有效音频的画布节点');
      return;
    }
    const cleanVoiceName = (
      quickCloneName.trim() ||
      normalizeCharacterName(draft.name) ||
      srcNode.data.title ||
      '角色音色'
    ).slice(0, 48);
    const isIcl = isVolcengineIcl20Model(quickCloneModel);
    const trimmedSpk = quickCloneSpeakerId.trim();
    if (isIcl && trimmedSpk && !/^S_[A-Za-z0-9_-]{2,}$/.test(trimmedSpk)) {
      setQuickCloneError('火山 ICL 2.0 槽位 ID 须以 S_ 开头（例如 S_xxxxxxxx）');
      return;
    }

    const originEditingKey = editingKeyRef.current;
    const originDraftId = draftRef.current.id;
    const isStaleDraftTarget = () =>
      !openRef.current ||
      editingKeyRef.current !== originEditingKey ||
      draftRef.current.id !== originDraftId;

    setQuickCloning(true);
    setQuickCloneError('');
    if (confirmOverwrite) {
      setQuickCloneOverwriteInfo(null);
    }
    try {
      const rec = await enrollVoiceCloneApi({
        audio_node_id: srcNode.id,
        name: cleanVoiceName,
        target_model: quickCloneModel,
        ...(isIcl && trimmedSpk ? { speaker_id: trimmedSpk } : {}),
        confirm_overwrite: confirmOverwrite,
      });
      setVoiceClones((prev) => [rec, ...prev.filter((item) => item.id !== rec.id)]);
      if (isStaleDraftTarget()) {
        return;
      }
      setQuickCloneOverwriteInfo(null);
      const canonicalSpec =
        rec.model_spec || resolveCanonicalNodeModel('audio', rec.target_model || quickCloneModel);
      setDraft((d) => ({
        ...d,
        voice_clone_id: rec.id,
        voice_model_spec: canonicalSpec,
        voice_reference_audio_url: rec.source_audio_url || srcNode.data.output?.url || null,
        voice_id: null,
      }));
      setQuickCloneOpen(false);
      showToast(
        `已复刻并绑定音色「${rec.name || cleanVoiceName}」${rec.cache_hit ? '（命中缓存）' : ''}`,
        'success',
      );
    } catch (err) {
      if (isStaleDraftTarget()) {
        return;
      }
      if (err instanceof VoiceCloneOverwriteConfirmError) {
        setQuickCloneOverwriteInfo(err.info);
        setQuickCloneError('');
        return;
      }
      setQuickCloneOverwriteInfo(null);
      const msg = err instanceof Error ? err.message : '复刻画布音频失败';
      setQuickCloneError(msg);
      showToast(msg, 'warning');
    } finally {
      setQuickCloning(false);
    }
  };

  const refCount = draft.reference_image_urls.length;
  const isRefLimitReached = refCount >= MAX_CHARACTER_REF_IMAGES;

  const readyVoiceClones = voiceClones.filter((vc) => vc.status === 'ready' || !vc.status);
  const selectedDraftClone = draft.voice_clone_id
    ? voiceClones.find((vc) => vc.id === draft.voice_clone_id) ?? null
    : null;
  const draftAuditionUrl =
    selectedDraftClone?.source_audio_url || draft.voice_reference_audio_url || null;
  const isDraftAuditionPlaying = Boolean(draftAuditionUrl && auditionPlayingUrl === draftAuditionUrl);
  const voiceSelectValue = draft.voice_clone_id
    ? `clone:${draft.voice_clone_id}`
    : draft.voice_id
      ? `preset:${draft.voice_id}`
      : '';

  return (
    <>
      {createPortal(
        <div
          role="dialog"
          aria-modal="true"
          aria-label="角色资产卡管理"
          style={{ zIndex: LAYERS.CHARACTER_MODAL }}
          onPointerDown={(e) => {
            backdropPointerDownRef.current = e.target === e.currentTarget;
          }}
          onPointerUp={(e) => {
            if (e.target !== e.currentTarget) backdropPointerDownRef.current = false;
          }}
          onClick={(e) => {
            if (quickCloning) {
              backdropPointerDownRef.current = false;
              return;
            }
            const shouldClose =
              e.target === e.currentTarget &&
              backdropPointerDownRef.current &&
              !saving &&
              !quickCloning;
            backdropPointerDownRef.current = false;
            if (shouldClose) guardUnsavedChanges(() => openCharacterModal(false));
          }}
          onKeyDown={(e) => {
            if (e.key !== 'Escape') e.stopPropagation();
          }}
          className={`fixed inset-0 flex items-center justify-center p-4 sm:p-6 transition-opacity duration-180 ${
            presence.active ? 'bg-scrim opacity-100 backdrop-blur-[6px]' : 'pointer-events-none opacity-0'
          }`}
        >
      <div
        onClick={(e) => e.stopPropagation()}
        className={`flex h-[min(680px,calc(100dvh-32px))] w-[min(980px,calc(100vw-32px))] sm:h-[min(680px,calc(100dvh-48px))] sm:w-[min(980px,calc(100vw-48px))] flex-col overflow-hidden rounded-[22px] border border-line-strong/80 bg-shell/96 text-[13px] text-fg shadow-lm-lg backdrop-blur-2xl transition-[opacity,transform] duration-200 ease-[cubic-bezier(0.2,0.8,0.2,1)] ${
          presence.active ? 'scale-100 opacity-100' : 'scale-[0.98] opacity-0'
        }`}
      >
        <input
          ref={fileInputRef}
          type="file"
          accept="image/*"
          className="hidden"
          onChange={(e) => {
            const f = e.target.files?.[0];
            e.target.value = '';
            void handleUploadLocalRef(f);
          }}
        />

        {/* Header */}
        <header className="flex shrink-0 items-center justify-between gap-4 border-b border-line px-6 py-4">
          <div className="flex min-w-0 flex-1 items-center gap-3">
            <div className="flex h-9 w-9 shrink-0 items-center justify-center rounded-[10px] border border-line bg-control text-accent">
              <UserRound className="h-4 w-4" />
            </div>
            <h2 className="truncate text-[16px] leading-6 font-semibold text-fg">角色资产卡</h2>
          </div>

          <IconButton
            disabled={saving || quickCloning}
            onClick={() => {
              if (quickCloning) return;
              guardUnsavedChanges(() => openCharacterModal(false));
            }}
            aria-label="关闭"
            className="-mr-1.5"
          >
            <X className="h-4 w-4" />
          </IconButton>
        </header>

        {/* Body: Left Scope + Cards List | Right Editor / Inspector */}
        <div className="grid min-h-0 flex-1 grid-cols-1 overflow-y-auto md:grid-cols-[368px_minmax(0,1fr)] md:overflow-hidden">
          {/* Left Column */}
          <div className="flex min-h-0 flex-col border-b border-line bg-panel/60 p-5 sm:p-6 md:border-r md:border-b-0">
            <SegmentedControl<CardScopeTab>
              fullWidth
              size="md"
              value={scope}
              onChange={(next) => {
                if (next === scope) return;
                guardUnsavedChanges(() => {
                  setScope(next);
                  draftBaselineRef.current = '';
                  setEditingKey(null);
                  setFormError('');
                });
              }}
              options={[
                {
                  value: 'project',
                  icon: <FolderOpen className="h-3.5 w-3.5 shrink-0" />,
                  label: activeFolderId
                    ? `项目共享 (${folderCards.length})`
                    : '项目共享',
                },
                {
                  value: 'canvas',
                  icon: <Layers className="h-3.5 w-3.5 shrink-0" />,
                  label: `当前画布 (${canvasCards.length})`,
                },
              ]}
            />

            {/* Scope Subtitle & Add CTA */}
            <div className="mt-3 mb-2.5 flex items-center justify-between gap-2 px-0.5">
              <div
                title={
                  scope === 'project'
                    ? activeFolderId
                      ? `项目「${activeFolderName || '当前项目'}」全分集共享`
                      : '独立画布未归属项目文件夹'
                    : `仅「${activeCanvasTitle}」生效（同名角色卡优先覆盖项目卡）`
                }
                className="min-w-0 truncate text-[12px] text-fg-muted"
              >
                {scope === 'project'
                  ? activeFolderId
                    ? activeFolderName || '当前项目'
                    : '未归属项目'
                  : activeCanvasTitle}
              </div>

              {scope === 'project' && !activeFolderId ? null : canEditCurrentTab ? (
                <Button
                  variant="primary"
                  size="sm"
                  icon={<Plus className="h-3.5 w-3.5" />}
                  onClick={handleStartNew}
                >
                  新建角色
                </Button>
              ) : (
                <Badge tone="neutral">
                  <Lock className="h-3 w-3" />
                  <span>只读</span>
                </Badge>
              )}
            </div>

            {/* Cards List */}
            <div className="min-h-0 flex-1 space-y-2 overflow-y-auto pr-0.5">
              {scope === 'project' && !activeFolderId ? (
                <div className="flex h-full flex-col justify-center rounded-[12px] border border-dashed border-line">
                  <EmptyState
                    icon={<FolderOpen className="h-5 w-5" />}
                    title="当前为独立单张画布"
                    description="请切换到「当前画布」创建角色；当画布归入项目后，项目共享角色卡将跨分集自动生效。"
                    action={
                      <Button
                        variant="primary"
                        size="sm"
                        onClick={() =>
                          guardUnsavedChanges(() => {
                            setScope('canvas');
                            draftBaselineRef.current = '';
                            setEditingKey(null);
                            setFormError('');
                          })
                        }
                      >
                        切换到当前画布角色卡
                      </Button>
                    }
                    className="py-8"
                  />
                </div>
              ) : loading && currentCards.length === 0 ? (
                <div className="space-y-2">
                  <Skeleton className="h-24 w-full rounded-[12px]" />
                  <Skeleton className="h-24 w-full rounded-[12px]" />
                </div>
              ) : currentCards.length === 0 ? (
                <div className="flex h-full flex-col justify-center rounded-[12px] border border-dashed border-line">
                  <EmptyState
                    icon={<UserRound className="h-5 w-5" />}
                    title={`暂无${scope === 'project' ? '项目共享' : '当前画布'}角色卡`}
                    description="新建角色或在任意图片节点上右键「存为角色资产卡」，即可锁定人物外观与配音。"
                    action={
                      canEditCurrentTab ? (
                        <Button
                          variant="secondary"
                          size="sm"
                          icon={<Plus className="h-3.5 w-3.5" />}
                          onClick={handleStartNew}
                        >
                          新建角色资产卡
                        </Button>
                      ) : undefined
                    }
                    className="py-8"
                  />
                </div>
              ) : (
                currentCards.map((card) => {
                  const isEditingThis = editingKey === card.id;
                  const avatar = card.avatar_url || card.reference_image_urls?.[0] || '';
                  const matchedClone = card.voice_clone_id
                    ? voiceClones.find((vc) => vc.id === card.voice_clone_id)
                    : card.voice_id
                      ? voiceClones.find(
                          (vc) => vc.id === card.voice_id || vc.vendor_voice_id === card.voice_id,
                        )
                      : undefined;
                  const voiceMeta = card.voice_id
                    ? ALL_AUDIO_VOICE_OPTIONS.find((v) => v.id === card.voice_id)
                    : null;
                  const voicePresetVendor =
                    !matchedClone && !card.voice_clone_id && card.voice_id && card.voice_id !== 'auto'
                      ? getVoicePresetProvider(card.voice_id)
                      : null;
                  const voiceVendorTag =
                    voicePresetVendor === 'minimax'
                      ? 'MiniMax · '
                      : voicePresetVendor === 'volcengine'
                        ? '火山 · '
                        : '';
                  const cardVoiceLabel = matchedClone
                    ? `复刻 · ${matchedClone.name}`
                    : card.voice_clone_id
                      ? `复刻音色${card.voice_model_spec ? ` (${getShortNodeModelLabel('audio', card.voice_model_spec)})` : ''}`
                      : voiceMeta
                        ? `${voiceVendorTag}${voiceMeta.label}`
                        : card.voice_id
                          ? `${voiceVendorTag}${card.voice_id}`
                          : null;
                  const isCardClonedVoice = Boolean(matchedClone || card.voice_clone_id);

                  return (
                    <div
                      key={card.id}
                      onClick={() => handleStartEdit(card)}
                      className={`group rounded-[12px] border p-3 transition-colors cursor-pointer ${
                        isEditingThis
                          ? 'border-accent bg-accent-soft/35 shadow-lm-sm'
                          : 'border-line bg-panel hover:border-line-strong'
                      }`}
                    >
                      <div className="flex items-start gap-3">
                        <div className="flex h-11 w-11 shrink-0 items-center justify-center overflow-hidden rounded-[10px] border border-line bg-control">
                          {avatar ? (
                            <img
                              src={avatar}
                              alt={card.name}
                              className="h-full w-full object-cover"
                            />
                          ) : (
                            <UserRound className="h-5 w-5 text-fg-faint" />
                          )}
                        </div>

                        <div className="min-w-0 flex-1">
                          <div className="flex items-center justify-between gap-1.5">
                            <div className="flex min-w-0 items-center gap-1.5">
                              <Badge tone="accent" className="max-w-[160px] truncate text-[12px]">
                                @{card.name}
                              </Badge>
                              {card.role_tag && <Badge tone="neutral">{card.role_tag}</Badge>}
                            </div>

                            {canEditCurrentTab && (
                              <div className="flex shrink-0 items-center gap-0.5 opacity-0 transition-opacity group-hover:opacity-100">
                                <IconButton
                                  size="xs"
                                  title="编辑角色卡"
                                  onClick={(e) => {
                                    e.stopPropagation();
                                    handleStartEdit(card);
                                  }}
                                >
                                  <Pencil className="h-3 w-3" />
                                </IconButton>
                                <IconButton
                                  size="xs"
                                  tone="danger"
                                  title="删除角色卡"
                                  onClick={(e) => {
                                    e.stopPropagation();
                                    setPendingDeleteCard(card);
                                  }}
                                >
                                  <Trash2 className="h-3 w-3" />
                                </IconButton>
                              </div>
                            )}
                          </div>

                          <p className="mt-1.5 line-clamp-2 text-[12px] leading-relaxed text-fg-muted">
                            {card.description || '暂未填写外观描述'}
                          </p>

                          {card.aliases && card.aliases.length > 0 && (
                            <p className="mt-1 truncate text-[11px] text-fg-faint">
                              别名：{card.aliases.slice(0, 3).join('、')}
                              {card.aliases.length > 3 ? ` +${card.aliases.length - 3}` : ''}
                            </p>
                          )}

                          <div className="mt-2 flex flex-wrap items-center justify-between gap-1.5">
                            <div className="flex items-center gap-1.5 text-[11px] text-fg-faint tabular-nums">
                              <span>参考图 {card.reference_image_urls?.length ?? 0} 张</span>
                              {card.ark_asset_id && (
                                <>
                                  <span>·</span>
                                  <span
                                    title={card.ark_asset_id}
                                    className="font-mono text-[10px] text-accent"
                                  >
                                    Asset ID
                                  </span>
                                </>
                              )}
                              {cardVoiceLabel && (
                                <>
                                  <span>·</span>
                                  <span
                                    className={`inline-flex max-w-[140px] items-center gap-0.5 truncate ${
                                      isCardClonedVoice ? 'font-medium text-accent' : 'text-fg-muted'
                                    }`}
                                    title={cardVoiceLabel}
                                  >
                                    {isCardClonedVoice ? (
                                      <Mic className="h-3 w-3 shrink-0" />
                                    ) : (
                                      <Volume2 className="h-3 w-3 shrink-0" />
                                    )}
                                    <span className="truncate">{cardVoiceLabel}</span>
                                  </span>
                                </>
                              )}
                            </div>

                            {canEditActiveCanvas && (
                              <button
                                type="button"
                                onClick={(e) => {
                                  e.stopPropagation();
                                  handleInsertToChat(card);
                                }}
                                className="inline-flex h-6 items-center gap-1 rounded-[6px] border border-line bg-control px-2 text-[11px] font-medium text-fg transition-colors hover:border-accent/40 hover:bg-accent-soft hover:text-accent cursor-pointer"
                              >
                                <AtSign className="h-2.5 w-2.5" />
                                <span>插入 @角色</span>
                              </button>
                            )}
                          </div>
                        </div>
                      </div>
                    </div>
                  );
                })
              )}
            </div>
          </div>

          {/* Right Column: Card Form / Detail View */}
          <div className="flex min-h-0 flex-col justify-between overflow-y-auto p-6">
            {editingKey === null ? (
              <div className="flex h-full flex-col justify-center">
                <EmptyState
                  icon={<Sparkles className="h-5 w-5 text-accent" />}
                  title="选择左侧角色卡查看编辑，或新建角色资产卡"
                  description="创建后，在画布任意生图/生视频节点的提示词或主对话中输入 @角色名，即可自动带入参考图锚点、外貌服装特征与配音设定。"
                  action={
                    canEditCurrentTab && !(scope === 'project' && !activeFolderId) ? (
                      <Button
                        variant="primary"
                        icon={<Plus className="h-4 w-4" />}
                        onClick={handleStartNew}
                      >
                        新建角色资产卡
                      </Button>
                    ) : undefined
                  }
                />
              </div>
            ) : (
              <>
                <div className="space-y-4">
                  <div className="flex flex-wrap items-center justify-between gap-2 border-b border-line pb-3">
                    <div className="flex items-center gap-2 text-[14px] font-semibold text-fg">
                      <span>
                        {editingKey === 'new'
                          ? '新建角色资产卡'
                          : canEditCurrentTab
                            ? '编辑角色'
                            : '查看角色'}
                      </span>
                      {normalizeCharacterName(draft.name) && (
                        <Badge tone="accent">@{normalizeCharacterName(draft.name)}</Badge>
                      )}
                    </div>
                    {editingKey !== 'new' && canEditActiveCanvas && persistedOrDraftName && (
                      <Button
                        variant="secondary"
                        size="sm"
                        loading={saving}
                        disabled={saving || uploadingRef}
                        icon={<AtSign className="h-3 w-3" />}
                        onClick={() => void handleInsertEditingCardToChat()}
                      >
                        插入 @{persistedOrDraftName} 到对话
                      </Button>
                    )}
                  </div>

                  {formError && (
                    <div className="rounded-[8px] border border-danger/30 bg-danger/10 px-3 py-2 text-[12px] text-danger">
                      {formError}
                    </div>
                  )}

                  {/* Name & Role Tag */}
                  <div className="grid grid-cols-1 gap-3 sm:grid-cols-[1fr_auto]">
                    <label className="block">
                      <span className="mb-1.5 block text-[12px] font-medium text-fg">
                        角色名称 <span className="text-danger">*</span>
                      </span>
                      <div className="relative">
                        <span className="pointer-events-none absolute top-1/2 left-3 -translate-y-1/2 font-mono text-[13px] text-accent">
                          @
                        </span>
                        <Input
                          type="text"
                          disabled={!canEditCurrentTab}
                          maxLength={48}
                          value={draft.name}
                          onChange={(e) =>
                            setDraft((d) => ({ ...d, name: e.target.value.replace(/^@+/, '') }))
                          }
                          placeholder="例如：林夏、Lin Xia、天台霓虹街景"
                          className="pl-7"
                        />
                      </div>
                    </label>

                    <div>
                      <span className="mb-1.5 block text-[12px] font-medium text-fg">
                        定位标签
                      </span>
                      <div className="flex flex-wrap items-center gap-1">
                        {ROLE_TAG_PRESETS.map((tag) => (
                          <Chip
                            key={tag}
                            disabled={!canEditCurrentTab}
                            active={draft.role_tag === tag}
                            onClick={() => setDraft((d) => ({ ...d, role_tag: tag }))}
                            className="h-8"
                          >
                            {tag}
                          </Chip>
                        ))}
                      </div>
                    </div>
                  </div>

                  {/* Aliases */}
                  <div className="block">
                    <label className="block">
                      <span className="mb-1.5 block text-[12px] font-medium text-fg tabular-nums">
                        别名 / 昵称（可选 · {parsedAliases.length}/12）
                      </span>
                      <Input
                        type="text"
                        disabled={!canEditCurrentTab}
                        value={draft.aliasesText}
                        onChange={(e) =>
                          setDraft((d) => ({ ...d, aliasesText: e.target.value }))
                        }
                        placeholder="例如：阿夏、女主、LinXia"
                      />
                    </label>
                    {parsedAliases.length > 0 && (
                      <div className="mt-1.5 flex flex-wrap items-center gap-1">
                        {parsedAliases.map((alias, aIdx) => (
                          <span
                            key={`alias_pill_${aIdx}`}
                            className="inline-flex max-w-[160px] truncate rounded-[5px] border border-accent/25 bg-accent-soft/65 px-1.5 py-0.5 text-[11px] font-medium text-accent"
                          >
                            @{alias}
                          </span>
                        ))}
                      </div>
                    )}
                  </div>

                  {/* Appearance & Outfit Description */}
                  <label className="block">
                    <span className="mb-1.5 block text-[12px] font-medium text-fg">
                      外貌特征与固定服装设定
                    </span>
                    <Textarea
                      rows={3}
                      disabled={!canEditCurrentTab}
                      value={draft.description}
                      onChange={(e) => setDraft((d) => ({ ...d, description: e.target.value }))}
                      placeholder="描述发型发色、五官气质、标志性服装配饰等跨镜头保持不变的视觉锚点..."
                      className="resize-none"
                    />
                  </label>

                  {/* Reference Images Picker */}
                  <div>
                    <div className="mb-1.5 flex flex-wrap items-center justify-between gap-2">
                      <span className="text-[12px] font-medium text-fg tabular-nums">
                        角色参考图锚点 ({refCount}/{MAX_CHARACTER_REF_IMAGES})
                      </span>
                      {canEditCurrentTab && (
                        <div className="flex items-center gap-1.5">
                          <Button
                            variant="secondary"
                            size="sm"
                            loading={uploadingRef}
                            disabled={uploadingRef || isRefLimitReached}
                            title={
                              isRefLimitReached
                                ? `最多绑定 ${MAX_CHARACTER_REF_IMAGES} 张参考图，请先移除已有参考图`
                                : undefined
                            }
                            icon={<Upload className="h-3 w-3" />}
                            onClick={() => fileInputRef.current?.click()}
                          >
                            上传本地图
                          </Button>

                          {canvasImageNodes.length > 0 && (
                            <Button
                              variant={canvasPickerOpen ? 'primary' : 'secondary'}
                              size="sm"
                              icon={<ImagePlus className="h-3 w-3" />}
                              onClick={() => setCanvasPickerOpen((v) => !v)}
                            >
                              从当前画布选图 ({canvasImageNodes.length})
                            </Button>
                          )}
                        </div>
                      )}
                    </div>
                    {canEditCurrentTab && isRefLimitReached && (
                      <p className="mb-1.5 text-[11px] text-warn">
                        已达 {MAX_CHARACTER_REF_IMAGES} 张参考图上限，移除已有参考图后可继续添加
                      </p>
                    )}

                    {draft.reference_image_urls.length === 0 ? (
                      <div className="rounded-[10px] border border-dashed border-line bg-panel/60 px-4 py-4 text-center text-[12px] text-fg-faint">
                        上传角色三视图/定妆照，或从画布现有图片节点中选择作为跨镜头视觉参考
                      </div>
                    ) : (
                      <div className="flex flex-wrap gap-2">
                        {draft.reference_image_urls.map((url, idx) => {
                          const isAvatar =
                            (draft.avatar_url || draft.reference_image_urls[0]) === url;
                          return (
                            <div
                              key={`${url}_${idx}`}
                              className="group/rimg relative h-16 w-16 overflow-hidden rounded-[10px] border border-line bg-control"
                            >
                              <img src={url} alt="" className="h-full w-full object-cover" />
                              {canEditCurrentTab && (
                                <>
                                  <button
                                    type="button"
                                    title={isAvatar ? '当前主头像' : '设为主头像'}
                                    onClick={() => setDraft((d) => ({ ...d, avatar_url: url }))}
                                    className={`absolute bottom-1 left-1 flex h-5 w-5 items-center justify-center rounded-[6px] transition cursor-pointer ${
                                      isAvatar
                                        ? 'bg-accent text-accent-fg opacity-100'
                                        : 'bg-elevated/85 text-fg opacity-0 group-hover/rimg:opacity-100 hover:bg-accent hover:text-accent-fg'
                                    }`}
                                  >
                                    <Star className="h-2.5 w-2.5 fill-current" />
                                  </button>
                                  <button
                                    type="button"
                                    title="移除该参考图"
                                    onClick={() => handleToggleCanvasImageUrl(url)}
                                    className="absolute top-1 right-1 flex h-5 w-5 items-center justify-center rounded-[6px] bg-elevated/85 text-fg opacity-0 transition group-hover/rimg:opacity-100 hover:bg-danger hover:text-white cursor-pointer"
                                  >
                                    <X className="h-2.5 w-2.5" />
                                  </button>
                                </>
                              )}
                            </div>
                          );
                        })}
                      </div>
                    )}

                    {/* Inline Canvas Image Picker Drawer */}
                    {canEditCurrentTab && canvasPickerOpen && canvasImageNodes.length > 0 && (
                      <div className="mt-2.5 rounded-[10px] border border-line bg-panel p-2.5">
                        <div className="grid max-h-32 grid-cols-5 gap-2 overflow-y-auto sm:grid-cols-6">
                          {canvasImageNodes.map((nd) => {
                            const u = nd.data.output?.url || nd.data.output?.thumbnail_url || '';
                            const picked = draft.reference_image_urls.includes(u);
                            const blockedByLimit = !picked && isRefLimitReached;
                            return (
                              <button
                                key={nd.id}
                                type="button"
                                disabled={blockedByLimit}
                                onClick={() => handleToggleCanvasImageUrl(u)}
                                title={
                                  blockedByLimit
                                    ? `已达 ${MAX_CHARACTER_REF_IMAGES} 张参考图上限`
                                    : nd.data.title
                                }
                                className={`relative aspect-square overflow-hidden rounded-[8px] border-2 transition ${
                                  picked
                                    ? 'border-accent cursor-pointer'
                                    : blockedByLimit
                                      ? 'border-transparent opacity-35 cursor-not-allowed'
                                      : 'border-transparent opacity-80 hover:opacity-100 cursor-pointer'
                                }`}
                              >
                                <img
                                  src={nd.data.output?.thumbnail_url || u}
                                  alt={nd.data.title}
                                  className="h-full w-full object-cover"
                                />
                                {picked && (
                                  <span className="absolute top-1 right-1 flex h-4 w-4 items-center justify-center rounded-[4px] bg-accent text-accent-fg">
                                    <Check className="h-2.5 w-2.5 stroke-[2.5]" />
                                  </span>
                                )}
                              </button>
                            );
                          })}
                        </div>
                      </div>
                    )}
                  </div>

                  {/* Ark Portrait Asset ID (Optional) */}
                  <div className="rounded-[10px] border border-line bg-panel/60 p-3">
                    <div className="mb-1.5 flex flex-wrap items-center justify-between gap-2">
                      <span className="inline-flex items-center gap-1 text-[12px] font-medium text-fg">
                        <span>火山方舟人像 Asset ID (可选)</span>
                        <HelpTip
                          label="Seedance 2.5 / 2.0 不支持直接上传未授权真人照片；写实人像请填写方舟虚拟人像库或已授权人像 Asset ID（纯文生图原图与非人脸素材不受限）。"
                          ariaLabel="火山方舟人像 Asset ID 合规说明"
                        />
                      </span>
                      <a
                        href={ARK_AVATAR_LIBRARY_URL}
                        target="_blank"
                        rel="noopener noreferrer"
                        className="inline-flex items-center gap-1 text-[11px] font-medium text-accent hover:underline"
                      >
                        <span>前往方舟「虚拟人像库」免费获取 ↗</span>
                        <ExternalLink className="h-3 w-3 shrink-0" />
                      </a>
                    </div>
                    <Input
                      type="text"
                      disabled={!canEditCurrentTab}
                      value={draft.ark_asset_id}
                      onChange={(e) =>
                        setDraft((d) => ({ ...d, ark_asset_id: e.target.value }))
                      }
                      placeholder="asset://asset-2026..."
                      className="font-mono text-[12px]"
                    />
                    {draft.ark_asset_id.trim() &&
                      !ARK_ASSET_ID_RE.test(
                        normalizeArkAssetIdInput(draft.ark_asset_id) ?? '',
                      ) && (
                        <p className="mt-1 text-[11px] text-warn">
                          格式提示：请以 <code className="font-mono">asset://asset-</code> 开头（例如{' '}
                          <code className="font-mono">asset://asset-20260401...</code>）
                        </p>
                      )}
                  </div>

                  {/* Voice Preset / Cloned Voice & Negative Prompt */}
                  <div className="space-y-3">
                    <div className="rounded-[10px] border border-line bg-panel/60 p-3">
                      <div className="mb-1.5 flex flex-wrap items-center justify-between gap-2">
                        <span className="inline-flex items-center gap-1.5 text-[12px] font-medium text-fg">
                          <Mic className="h-3.5 w-3.5 text-accent" />
                          <span>固定配音音色（复刻音色 / 内置预设）</span>
                        </span>
                        {canEditCurrentTab && (
                          <Button
                            variant={quickCloneOpen ? 'primary' : 'secondary'}
                            size="sm"
                            disabled={quickCloning}
                            icon={<AudioLines className="h-3 w-3" />}
                            onClick={() => {
                              setQuickCloneError('');
                              setQuickCloneOverwriteInfo(null);
                              setQuickCloneOpen((v) => {
                                const nextOpen = !v;
                                if (nextOpen) {
                                  const firstAudio = canvasAudioNodes[0];
                                  setQuickCloneNodeId((prev) =>
                                    prev && canvasAudioNodes.some((n) => n.id === prev)
                                      ? prev
                                      : (firstAudio?.id ?? ''),
                                  );
                                  setQuickCloneName(
                                    normalizeCharacterName(draft.name) ||
                                      firstAudio?.data.title ||
                                      '',
                                  );
                                }
                                return nextOpen;
                              });
                            }}
                          >
                            从画布音频一键复刻
                          </Button>
                        )}
                      </div>

                      <div className="flex items-center gap-2">
                        <select
                          disabled={!canEditCurrentTab}
                          value={voiceSelectValue}
                          onChange={(e) => {
                            const rawVal = e.target.value;
                            stopAudition();
                            if (!rawVal) {
                              setDraft((d) => ({
                                ...d,
                                voice_id: null,
                                voice_clone_id: null,
                                voice_model_spec: null,
                                voice_reference_audio_url: null,
                              }));
                              return;
                            }
                            if (rawVal.startsWith('clone:')) {
                              const cid = rawVal.slice('clone:'.length);
                              const vc = voiceClones.find((item) => item.id === cid);
                              if (vc) {
                                const canonicalSpec =
                                  vc.model_spec ||
                                  (vc.target_model
                                    ? resolveCanonicalNodeModel('audio', vc.target_model)
                                    : null);
                                setDraft((d) => ({
                                  ...d,
                                  voice_clone_id: vc.id,
                                  voice_model_spec: canonicalSpec,
                                  voice_reference_audio_url: vc.source_audio_url ?? null,
                                  voice_id: null,
                                }));
                              } else {
                                setDraft((d) => ({
                                  ...d,
                                  voice_clone_id: cid,
                                  voice_id: null,
                                }));
                              }
                              return;
                            }
                            const pid = rawVal.startsWith('preset:')
                              ? rawVal.slice('preset:'.length)
                              : rawVal;
                            const cleanPid = pid || null;
                            const presetVendor =
                              cleanPid && cleanPid !== 'auto'
                                ? getVoicePresetProvider(cleanPid)
                                : null;
                            const nextVoiceModelSpec =
                              presetVendor === 'minimax'
                                ? 'minimax:speech-2.8-hd'
                                : presetVendor === 'volcengine'
                                  ? 'volcengine:doubao-seed-audio-1-5-261128'
                                  : null;
                            setDraft((d) => ({
                              ...d,
                              voice_id: cleanPid,
                              voice_clone_id: null,
                              voice_model_spec: nextVoiceModelSpec,
                              voice_reference_audio_url: null,
                            }));
                          }}
                          className="h-8 min-w-0 flex-1 rounded-[8px] border border-line bg-control px-3 text-[13px] text-fg outline-none transition-colors focus:border-accent focus:bg-panel focus:ring-2 focus:ring-accent-ring disabled:opacity-50"
                        >
                          <option value="">不绑定特定音色</option>
                          <optgroup label="我的复刻音色（高保真）">
                            {readyVoiceClones.map((vc) => (
                              <option key={vc.id} value={`clone:${vc.id}`}>
                                {vc.name} · {getShortNodeModelLabel('audio', vc.target_model)}
                                {typeof vc.source_duration_sec === 'number' &&
                                vc.source_duration_sec > 0
                                  ? ` (${vc.source_duration_sec.toFixed(1)}s)`
                                  : ''}
                              </option>
                            ))}
                            {draft.voice_clone_id &&
                              !readyVoiceClones.some((vc) => vc.id === draft.voice_clone_id) && (
                                <option value={`clone:${draft.voice_clone_id}`}>
                                  已绑定共享复刻音色（{draft.voice_clone_id}
                                  {draft.voice_model_spec
                                    ? ` · ${getShortNodeModelLabel('audio', draft.voice_model_spec)}`
                                    : ''}
                                  ）
                                </option>
                              )}
                            {readyVoiceClones.length === 0 && !draft.voice_clone_id && (
                              <option value="" disabled>
                                暂无复刻音色（可点右上角从画布音频一键复刻）
                              </option>
                            )}
                          </optgroup>
                          <optgroup label="火山豆包预设音色">
                            {AUDIO_VOICE_OPTIONS.map((v) => (
                              <option key={v.id} value={`preset:${v.id}`}>
                                [火山] {v.label}（{v.desc}）
                              </option>
                            ))}
                          </optgroup>
                          <optgroup label="MiniMax 情绪预设音色">
                            {MINIMAX_AUDIO_VOICE_OPTIONS.map((v) => (
                              <option key={v.id} value={`preset:${v.id}`}>
                                [MiniMax] {v.label}（{v.desc}）
                              </option>
                            ))}
                          </optgroup>
                          {!draft.voice_clone_id &&
                            draft.voice_id &&
                            !ALL_AUDIO_VOICE_OPTIONS.some((v) => v.id === draft.voice_id) && (
                              <optgroup label="自定义音色">
                                <option value={`preset:${draft.voice_id}`}>
                                  自定义音色 ({draft.voice_id})
                                </option>
                              </optgroup>
                            )}
                        </select>

                        <Tooltip
                          label={
                            draftAuditionUrl
                              ? isDraftAuditionPlaying
                                ? '停止试听参考音色'
                                : '试听该复刻音色参考音频'
                              : '选择带有参考音频的复刻音色后可试听'
                          }
                        >
                          <Button
                            variant="secondary"
                            size="sm"
                            disabled={!draftAuditionUrl}
                            onClick={() => toggleAuditionUrl(draftAuditionUrl)}
                            icon={
                              isDraftAuditionPlaying ? (
                                <Pause className="h-3.5 w-3.5" />
                              ) : (
                                <Play className="h-3.5 w-3.5 fill-current" />
                              )
                            }
                          >
                            {isDraftAuditionPlaying ? '停止' : '试听'}
                          </Button>
                        </Tooltip>
                      </div>

                      {draft.voice_clone_id ? (
                        <div className="mt-1.5 flex flex-wrap items-center gap-2 text-[11px] text-fg-faint">
                          {draft.voice_model_spec && (
                            <span className="rounded-[5px] border border-line bg-control px-1.5 py-0.5 text-[10px] font-medium text-fg-muted">
                              引擎：{getShortNodeModelLabel('audio', draft.voice_model_spec)}
                            </span>
                          )}
                          <span className="truncate font-mono text-[10px]">
                            ID: {draft.voice_clone_id}
                          </span>
                          {draft.voice_reference_audio_url && (
                            <span className="text-[10px] text-ok">已存参考音（支持跨成员复刻）</span>
                          )}
                        </div>
                      ) : draft.voice_id && draft.voice_id !== 'auto' ? (
                        <div className="mt-1.5 flex flex-wrap items-center gap-2 text-[11px] text-fg-faint">
                          <span className="rounded-[5px] border border-line bg-control px-1.5 py-0.5 text-[10px] font-medium text-fg-muted">
                            厂商：
                            {getVoicePresetProvider(draft.voice_id) === 'minimax'
                              ? 'MiniMax'
                              : getVoicePresetProvider(draft.voice_id) === 'volcengine'
                                ? '火山'
                                : '自定义'}
                          </span>
                          {draft.voice_model_spec && (
                            <span className="rounded-[5px] border border-line bg-control px-1.5 py-0.5 text-[10px] font-medium text-fg-muted">
                              引擎：{getShortNodeModelLabel('audio', draft.voice_model_spec)}
                            </span>
                          )}
                        </div>
                      ) : null}

                      {/* Inline Quick-Clone from Canvas Audio Drawer */}
                      {canEditCurrentTab && quickCloneOpen && (
                        <div className="mt-2.5 space-y-2.5 rounded-[10px] border border-line bg-elevated p-3">
                          {canvasAudioNodes.length === 0 ? (
                            <div className="text-[11px] leading-relaxed text-fg-faint">
                              当前画布暂无可用的纯音频节点。请先上传音频，或在视频节点打开工坊点击「提取选段音轨 (WAV)」。
                            </div>
                          ) : (
                            <>
                              <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                                <div>
                                  <span className="mb-1 block text-[11px] font-medium text-fg-muted">
                                    选择画布音频节点
                                  </span>
                                  <div className="flex items-center gap-1.5">
                                    <select
                                      disabled={quickCloning}
                                      value={quickCloneNodeId}
                                      onChange={(e) => {
                                        const nextId = e.target.value;
                                        setQuickCloneNodeId(nextId);
                                        setQuickCloneError('');
                                        setQuickCloneOverwriteInfo(null);
                                        const nd = canvasAudioNodes.find((n) => n.id === nextId);
                                        if (nd && !quickCloneName.trim()) {
                                          setQuickCloneName(
                                            normalizeCharacterName(draft.name) || nd.data.title || '',
                                          );
                                        }
                                      }}
                                      className="h-8 min-w-0 flex-1 rounded-[8px] border border-line bg-control px-2.5 text-[12px] text-fg outline-none focus:border-accent"
                                    >
                                      {canvasAudioNodes.map((nd) => {
                                        const dur = Number(nd.data.output?.duration ?? 0);
                                        return (
                                          <option key={nd.id} value={nd.id}>
                                            {nd.data.title || '音频节点'}
                                            {Number.isFinite(dur) && dur > 0
                                              ? ` (${dur.toFixed(1)}s)`
                                              : ''}
                                          </option>
                                        );
                                      })}
                                    </select>
                                    {(() => {
                                      const pickedNode = canvasAudioNodes.find(
                                        (n) => n.id === quickCloneNodeId,
                                      );
                                      const pickedUrl = pickedNode?.data.output?.url;
                                      const isPlayingPicked = Boolean(
                                        pickedUrl && auditionPlayingUrl === pickedUrl,
                                      );
                                      return (
                                        <IconButton
                                          size="sm"
                                          disabled={!pickedUrl}
                                          title={isPlayingPicked ? '停止试听' : '试听该音频节点'}
                                          onClick={() => toggleAuditionUrl(pickedUrl)}
                                        >
                                          {isPlayingPicked ? (
                                            <Pause className="h-3.5 w-3.5" />
                                          ) : (
                                            <Play className="h-3.5 w-3.5 fill-current" />
                                          )}
                                        </IconButton>
                                      );
                                    })()}
                                  </div>
                                </div>

                                <div>
                                  <span className="mb-1 block text-[11px] font-medium text-fg-muted">
                                    复刻引擎
                                  </span>
                                  <select
                                    disabled={quickCloning}
                                    value={quickCloneModel}
                                    onChange={(e) => {
                                      setQuickCloneModel(e.target.value);
                                      setQuickCloneOverwriteInfo(null);
                                      setQuickCloneError('');
                                    }}
                                    className="h-8 w-full rounded-[8px] border border-line bg-control px-2.5 text-[12px] text-fg outline-none focus:border-accent"
                                  >
                                    {VOICE_CLONE_MODELS.map((m) => (
                                      <option key={m.id} value={m.id}>
                                        {m.label}
                                        {m.recommended ? '（推荐）' : ''}
                                      </option>
                                    ))}
                                  </select>
                                </div>
                              </div>

                              <div className="flex flex-wrap items-center gap-2">
                                <Input
                                  type="text"
                                  disabled={quickCloning}
                                  maxLength={48}
                                  value={quickCloneName}
                                  onChange={(e) => {
                                    setQuickCloneName(e.target.value);
                                    if (quickCloneError) setQuickCloneError('');
                                  }}
                                  placeholder="音色名称（默认使用角色名）"
                                  className="min-w-[160px] flex-1"
                                />
                                <Button
                                  variant="primary"
                                  size="sm"
                                  loading={quickCloning}
                                  disabled={quickCloning || !quickCloneNodeId}
                                  icon={<Sparkles className="h-3.5 w-3.5" />}
                                  onClick={() => void handleQuickCloneFromCanvasAudio(false)}
                                >
                                  立即复刻并绑定
                                </Button>
                              </div>

                              {isVolcengineIcl20Model(quickCloneModel) && (
                                <div className="space-y-1.5 rounded-[8px] border border-warn/35 bg-warn/10 p-2 text-[11px]">
                                  <div className="flex items-start gap-1.5 text-amber-800 dark:text-warn">
                                    <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
                                    <span>
                                      火山 ICL 2.0 每个 S_... 槽位限 10 次覆写训练（新槽位或同音频缓存无需额外确认，覆写已有音色前将提示确认）。
                                    </span>
                                  </div>
                                  <Input
                                    type="text"
                                    disabled={quickCloning}
                                    value={quickCloneSpeakerId}
                                    onChange={(e) => {
                                      setQuickCloneSpeakerId(e.target.value);
                                      setQuickCloneOverwriteInfo(null);
                                      if (quickCloneError) setQuickCloneError('');
                                    }}
                                    placeholder="可选 S_... 槽位 ID（留空用设置默认槽位）"
                                    className="font-mono text-[11px]"
                                  />
                                </div>
                              )}

                              {quickCloneOverwriteInfo && (
                                <div className="space-y-2 rounded-[8px] border border-warn/50 bg-warn/12 p-2.5 text-[11px]">
                                  <div className="flex items-start gap-1.5 text-amber-900 dark:text-warn">
                                    <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
                                    <div className="space-y-0.5 leading-snug">
                                      <div className="font-semibold">
                                        确认覆写火山 ICL 2.0 槽位
                                        {quickCloneOverwriteInfo.speaker_id
                                          ? ` (${quickCloneOverwriteInfo.speaker_id})`
                                          : ''}
                                      </div>
                                      <div>
                                        当前槽位已绑定音色「
                                        {quickCloneOverwriteInfo.existing_name || '未命名音色'}」，
                                        已训练 {quickCloneOverwriteInfo.train_count}/
                                        {quickCloneOverwriteInfo.max_train_count} 次（剩余{' '}
                                        {quickCloneOverwriteInfo.remaining_train_count} 次）。
                                        继续覆写将消耗 1 次训练额度。
                                      </div>
                                    </div>
                                  </div>
                                  <div className="flex items-center justify-end gap-2">
                                    <Button
                                      variant="secondary"
                                      size="sm"
                                      disabled={quickCloning}
                                      onClick={() => setQuickCloneOverwriteInfo(null)}
                                    >
                                      取消
                                    </Button>
                                    <Button
                                      variant="primary"
                                      size="sm"
                                      loading={quickCloning}
                                      disabled={
                                        quickCloning ||
                                        quickCloneOverwriteInfo.remaining_train_count <= 0
                                      }
                                      onClick={() => void handleQuickCloneFromCanvasAudio(true)}
                                    >
                                      确认覆写并消耗 1 次额度
                                    </Button>
                                  </div>
                                </div>
                              )}

                              {quickCloneError && (
                                <div className="text-[11px] text-danger">{quickCloneError}</div>
                              )}
                            </>
                          )}
                        </div>
                      )}
                    </div>

                    <label className="block">
                      <span className="mb-1.5 block text-[12px] font-medium text-fg">
                        禁忌约束（可选）
                      </span>
                      <Input
                        type="text"
                        disabled={!canEditCurrentTab}
                        value={draft.negative_prompt}
                        onChange={(e) =>
                          setDraft((d) => ({ ...d, negative_prompt: e.target.value }))
                        }
                        placeholder="例如：不戴眼镜、避免古装元素..."
                      />
                    </label>
                  </div>
                </div>

                {/* Editor Footer */}
                {canEditCurrentTab && (
                  <div className="sticky bottom-0 z-10 -mx-6 -mb-6 mt-5 flex items-center justify-end gap-2 border-t border-line bg-panel/95 px-6 py-3.5 backdrop-blur">
                    <Button
                      variant="secondary"
                      disabled={saving}
                      onClick={() =>
                        guardUnsavedChanges(() => {
                          draftBaselineRef.current = '';
                          setEditingKey(null);
                          setFormError('');
                        })
                      }
                    >
                      取消
                    </Button>
                    <Button
                      variant="primary"
                      loading={saving}
                      disabled={saving || uploadingRef}
                      onClick={() => void handleSaveDraft()}
                    >
                      {editingKey === 'new' ? '创建角色资产卡' : '保存修改'}
                    </Button>
                  </div>
                )}
              </>
            )}
          </div>
        </div>
      </div>
    </div>,
        document.body,
      )}

      <ConfirmDialogModal
        open={Boolean(pendingDeleteCard)}
        danger
        loading={saving && Boolean(pendingDeleteCard)}
        confirmLabel="确认删除"
        title="删除角色资产卡"
        description={
          pendingDeleteCard
            ? `确定要删除${scope === 'project' ? '项目共享' : '当前画布'}角色资产卡「@${pendingDeleteCard.name}」吗？删除后将无法恢复。`
            : ''
        }
        onCancel={() => {
          if (!saving) setPendingDeleteCard(null);
        }}
        onConfirm={() => {
          if (pendingDeleteCard) {
            void handleDeleteCard(pendingDeleteCard);
          }
        }}
      />

      <ConfirmDialogModal
        open={Boolean(pendingDiscardAction)}
        danger
        confirmLabel="放弃更改"
        cancelLabel="继续编辑"
        title="放弃未保存的更改？"
        description="当前角色卡有尚未保存的修改，离开后这些更改将会丢失。"
        onCancel={() => setPendingDiscardAction(null)}
        onConfirm={() => {
          const nextAction = pendingDiscardAction;
          setPendingDiscardAction(null);
          draftBaselineRef.current = '';
          nextAction?.();
        }}
      />
    </>
  );
}
