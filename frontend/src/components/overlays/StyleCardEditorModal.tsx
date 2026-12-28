import { useEffect, useMemo, useRef, useState } from 'react';
import {
  Check,
  Image as ImageIcon,
  ImagePlus,
  Loader2,
  Palette,
  Sparkles,
  User,
  Users,
  Video,
  X,
} from 'lucide-react';
import {
  createStyleCardApi,
  extractStyleCardApi,
  updateStyleCardApi,
  uploadAssetFile,
} from '@/api';
import { MediaThumbPreview } from '@/components/common/MediaThumbPreview';
import {
  Badge,
  Button,
  Dialog,
  Input,
  SegmentedControl,
  Textarea,
} from '@/components/ui';
import { LAYERS } from '@/lib/layers';
import { validateMediaUploadFile } from '@/lib/mediaTools';
import { useCanvasStore } from '@/store/useCanvasStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import { useTeamStore } from '@/store/useTeamStore';
import type {
  LumenMediaNode,
  LumenNode,
  StyleCardCategory,
  StyleCardItem,
  StyleCardKind,
  StyleCardRecommendedModels,
} from '@/types/canvas';

export type StyleCardEditorMode = 'create' | 'edit' | 'fork';

export interface StyleCardEditorModalProps {
  open: boolean;
  mode: StyleCardEditorMode;
  initialCard?: StyleCardItem | null;
  onClose: () => void;
  onSaved: (saved: StyleCardItem) => void;
}

interface UploadedStyleRefAsset {
  localId: string;
  name: string;
  previewUrl: string;
  status: 'uploading' | 'done' | 'error';
  assetId?: string;
  remoteThumbUrl?: string;
  error?: string;
}

const EMPTY_NODES: LumenNode[] = [];
const MAX_EXTRACT_IMAGES = 6;
const VIDEO_EXT_RE = /\.(mp4|mov|webm|mkv|avi|m4v)(\?|$)/i;

const STYLE_CATEGORY_OPTIONS: { id: StyleCardCategory; label: string }[] = [
  { id: 'commercial_tvc', label: '商业广告光学' },
  { id: 'cinema_auteur', label: '电影作者大师' },
  { id: 'film_genre', label: '电影类型与纪实' },
  { id: 'animation_acg', label: '动漫番剧与潮玩' },
  { id: 'short_drama_social', label: '微短剧影调与社媒' },
  { id: 'fine_art_editorial', label: '美术史与摄影插画' },
];

const RATIO_OPTIONS: { value: string; label: string }[] = [
  { value: '', label: '不限默认画幅' },
  { value: '16:9', label: '16:9 横屏影视' },
  { value: '9:16', label: '9:16 竖屏短剧/社媒' },
  { value: '21:9', label: '21:9 电影宽银幕' },
  { value: '1:1', label: '1:1 方形封面' },
  { value: '4:3', label: '4:3 经典画幅' },
  { value: '3:4', label: '3:4 竖版图文海报' },
  { value: '3:2', label: '3:2 摄影纪实' },
  { value: '2:3', label: '2:3 竖版画报' },
  { value: '4:5', label: '4:5 杂志内页' },
];

function parseTagsInput(raw: string, maxItems = 16, maxLen = 32): string[] {
  const tokens = raw
    .split(/[,，、;；|\n]+/)
    .map((s) => s.replace(/\s+/g, ' ').trim().replace(/^#+/, '').slice(0, maxLen))
    .filter(Boolean);
  const seen = new Set<string>();
  const out: string[] = [];
  for (const tok of tokens) {
    const key = tok.toLowerCase();
    if (seen.has(key)) continue;
    seen.add(key);
    out.push(tok);
    if (out.length >= maxItems) break;
  }
  return out;
}

export function StyleCardEditorModal({
  open,
  mode,
  initialCard,
  onClose,
  onSaved,
}: StyleCardEditorModalProps) {
  const showToast = useRuntimeStore((s) => s.showToast);
  const activeCanvasId = useCanvasStore((s) => s.activeCanvasId);
  const activeSpaceType = useCanvasStore((s) => s.activeSpaceType);
  const activeCanvasTeamId = useCanvasStore(
    (s) => s.canvases.find((c) => c.id === s.activeCanvasId)?.team_id ?? null,
  );
  const canvasNodes = useCanvasStore((s) => (open ? s.nodes : EMPTY_NODES));

  const teams = useTeamStore((s) => s.teams);
  const activeTeamId = useTeamStore((s) => s.activeTeamId);
  const loadTeams = useTeamStore((s) => s.loadTeams);

  const defaultTeamId = useMemo(() => {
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

  // 1) Multimodal AI Extraction state
  const [uploadedRefs, setUploadedRefs] = useState<UploadedStyleRefAsset[]>([]);
  const [selectedNodeIds, setSelectedNodeIds] = useState<string[]>([]);
  const [showCanvasPicker, setShowCanvasPicker] = useState(false);
  const [hintText, setHintText] = useState('');
  const [extracting, setExtracting] = useState(false);
  const [clearExistingPreviews, setClearExistingPreviews] = useState(false);

  // 2) Structured Editable Form state
  const [spaceType, setSpaceType] = useState<'personal' | 'team'>('personal');
  const [selectedTeamId, setSelectedTeamId] = useState<string>('');
  const [kind, setKind] = useState<StyleCardKind>('style');
  const [category, setCategory] = useState<StyleCardCategory>('commercial_tvc');
  const [title, setTitle] = useState('');
  const [defaultRatio, setDefaultRatio] = useState('');
  const [summaryL0, setSummaryL0] = useState('');
  const [bibleMediumAnchor, setBibleMediumAnchor] = useState('');
  const [opticalAndColor, setOpticalAndColor] = useState('');
  const [cameraAndStaging, setCameraAndStaging] = useState('');
  const [pacingAndSound, setPacingAndSound] = useState('');
  const [safeZonesAndSpecs, setSafeZonesAndSpecs] = useState('');
  const [shotPromptFormula, setShotPromptFormula] = useState('');
  const [positiveGuardrails, setPositiveGuardrails] = useState('');
  const [tagsText, setTagsText] = useState('');
  const [aliases, setAliases] = useState<string[]>([]);
  const [inspectChecklist, setInspectChecklist] = useState<string[]>([]);
  const [recommendedModels, setRecommendedModels] =
    useState<StyleCardRecommendedModels | null>(null);

  const [saving, setSaving] = useState(false);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);

  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const uploadedRefsRef = useRef<UploadedStyleRefAsset[]>([]);
  uploadedRefsRef.current = uploadedRefs;
  const blobUrlsRef = useRef<Set<string>>(new Set());
  const uploadAbortsRef = useRef<Map<string, AbortController>>(new Map());
  const extractAbortRef = useRef<AbortController | null>(null);
  const wasOpenRef = useRef(false);
  const initKeyRef = useRef('');

  const revokeTrackedBlobUrl = (url?: string) => {
    if (url && url.startsWith('blob:')) {
      URL.revokeObjectURL(url);
      blobUrlsRef.current.delete(url);
    }
  };

  const cleanupModalUploads = () => {
    extractAbortRef.current?.abort();
    extractAbortRef.current = null;
    for (const ctrl of uploadAbortsRef.current.values()) {
      ctrl.abort();
    }
    uploadAbortsRef.current.clear();
    for (const url of blobUrlsRef.current) {
      URL.revokeObjectURL(url);
    }
    blobUrlsRef.current.clear();
  };

  useEffect(() => {
    if (!open) return;
    if (teams.length === 0) {
      void loadTeams().catch(() => {});
    }
  }, [open, teams.length, loadTeams]);

  // Abort in-flight uploads and revoke object URLs on unmount
  useEffect(() => {
    return () => {
      cleanupModalUploads();
    };
  }, []);

  // Initialize form on open or target card change
  useEffect(() => {
    if (!open) {
      cleanupModalUploads();
      setExtracting(false);
      if (wasOpenRef.current) {
        setUploadedRefs([]);
        setClearExistingPreviews(false);
      }
      wasOpenRef.current = false;
      initKeyRef.current = '';
      return;
    }

    const nextKey = `${mode}:${initialCard?.style_id ?? 'new'}`;
    if (wasOpenRef.current && initKeyRef.current === nextKey) return;
    wasOpenRef.current = true;
    initKeyRef.current = nextKey;

    cleanupModalUploads();
    setUploadedRefs([]);
    setSelectedNodeIds([]);
    setShowCanvasPicker(false);
    setHintText('');
    setExtracting(false);
    setClearExistingPreviews(false);
    setSaving(false);
    setErrorMsg(null);

    if ((mode === 'edit' || mode === 'fork') && initialCard) {
      const initSpace: 'personal' | 'team' =
        mode === 'edit'
          ? initialCard.space_type === 'team'
            ? 'team'
            : 'personal'
          : activeSpaceType === 'team' && Boolean(defaultTeamId)
            ? 'team'
            : 'personal';
      setSpaceType(initSpace);
      const validEditTeamId =
        mode === 'edit' &&
        initialCard.team_id &&
        (teams.length === 0 || teams.some((t) => t.id === initialCard.team_id))
          ? initialCard.team_id
          : '';
      setSelectedTeamId(validEditTeamId || defaultTeamId || '');
      const initKind: StyleCardKind = initialCard.kind === 'format' ? 'format' : 'style';
      setKind(initKind);
      setCategory(
        initKind === 'format'
          ? 'media_format'
          : initialCard.category && initialCard.category !== 'media_format'
            ? initialCard.category
            : 'commercial_tvc',
      );
      setTitle(
        mode === 'fork'
          ? `${initialCard.title}（定制）`.slice(0, 120)
          : initialCard.title || '',
      );
      setDefaultRatio(initialCard.default_ratio || '');
      setSummaryL0((initialCard.summary_l0 || '').slice(0, 136));
      setBibleMediumAnchor((initialCard.bible_medium_anchor || '').slice(0, 80));
      setOpticalAndColor((initialCard.optical_and_color || '').slice(0, 280));
      setCameraAndStaging((initialCard.camera_and_staging || '').slice(0, 280));
      setPacingAndSound((initialCard.pacing_and_sound || '').slice(0, 240));
      setSafeZonesAndSpecs((initialCard.safe_zones_and_specs || '').slice(0, 260));
      setShotPromptFormula((initialCard.shot_prompt_formula || '').slice(0, 280));
      setPositiveGuardrails((initialCard.positive_guardrails || '').slice(0, 220));
      setTagsText((initialCard.tags ?? []).join('，'));
      setAliases(initialCard.aliases ?? []);
      setInspectChecklist(initialCard.inspect_checklist ?? []);
      setRecommendedModels(initialCard.recommended_models ?? null);
    } else {
      const initSpace: 'personal' | 'team' =
        activeSpaceType === 'team' && Boolean(defaultTeamId) ? 'team' : 'personal';
      setSpaceType(initSpace);
      setSelectedTeamId(defaultTeamId || '');
      setKind('style');
      setCategory('commercial_tvc');
      setTitle('');
      setDefaultRatio('');
      setSummaryL0('');
      setBibleMediumAnchor('');
      setOpticalAndColor('');
      setCameraAndStaging('');
      setPacingAndSound('');
      setSafeZonesAndSpecs('');
      setShotPromptFormula('');
      setPositiveGuardrails('');
      setTagsText('');
      setAliases([]);
      setInspectChecklist([]);
      setRecommendedModels(null);
    }
  }, [open, mode, initialCard, activeSpaceType, defaultTeamId, teams]);

  useEffect(() => {
    if (!open) return;
    if (teams.length > 0) {
      if (!selectedTeamId || !teams.some((t) => t.id === selectedTeamId)) {
        setSelectedTeamId(defaultTeamId);
      }
    } else if (!selectedTeamId && defaultTeamId) {
      setSelectedTeamId(defaultTeamId);
    }
  }, [open, teams, selectedTeamId, defaultTeamId]);

  // Eligible current canvas visual nodes (image nodes or video nodes with an actual frame thumbnail)
  const eligibleCanvasNodes = useMemo(() => {
    if (!open || !activeCanvasId) return [];
    const list: {
      id: string;
      title: string;
      modality: 'image' | 'video';
      thumbUrl: string;
    }[] = [];
    for (const nd of canvasNodes) {
      if (nd.hidden || nd.type !== 'mediaNode') continue;
      const mNode = nd as LumenMediaNode;
      const mod = mNode.data.modality;
      const out = mNode.data.output;
      if (mod === 'image') {
        const thumb = (out?.thumbnail_url || out?.url || '').trim();
        if (thumb && !VIDEO_EXT_RE.test(thumb)) {
          list.push({
            id: mNode.id,
            title: mNode.data.title || '图像节点',
            modality: 'image',
            thumbUrl: thumb,
          });
        }
      } else if (mod === 'video') {
        const thumb = (out?.thumbnail_url || '').trim();
        if (thumb && !VIDEO_EXT_RE.test(thumb) && !thumb.startsWith('data:video/')) {
          list.push({
            id: mNode.id,
            title: mNode.data.title || '视频节点',
            modality: 'video',
            thumbUrl: thumb,
          });
        }
      }
    }
    return list;
  }, [open, activeCanvasId, canvasNodes]);

  useEffect(() => {
    if (!open) return;
    const eligibleSet = new Set(eligibleCanvasNodes.map((n) => n.id));
    setSelectedNodeIds((prev) =>
      prev.every((id) => eligibleSet.has(id))
        ? prev
        : prev.filter((id) => eligibleSet.has(id)),
    );
  }, [open, eligibleCanvasNodes]);

  const activeUploadCount = uploadedRefs.filter((r) => r.status === 'uploading').length;
  const completedAssetIds = useMemo(
    () =>
      uploadedRefs
        .filter((r) => r.status === 'done' && Boolean(r.assetId))
        .map((r) => r.assetId!),
    [uploadedRefs],
  );
  const hasNewPreviewRefs = completedAssetIds.length > 0 || selectedNodeIds.length > 0;
  const totalRefCount = uploadedRefs.length + selectedNodeIds.length;
  const remainingRefSlots = Math.max(0, MAX_EXTRACT_IMAGES - totalRefCount);

  const handleUploadFiles = async (files: File[]) => {
    if (files.length === 0) return;
    if (remainingRefSlots <= 0) {
      showToast(`最多可选择 ${MAX_EXTRACT_IMAGES} 张参考画面`, 'warning');
      return;
    }
    const slice = files.slice(0, remainingRefSlots);
    const validFiles: File[] = [];
    for (const file of slice) {
      const check = validateMediaUploadFile(file);
      if (!check.ok || check.modality !== 'image') {
        showToast(
          check.modality && check.modality !== 'image'
            ? '上传参考样图仅支持图片格式（JPG / PNG / WebP）'
            : check.error || '图片格式不支持',
          'warning',
        );
        continue;
      }
      validFiles.push(file);
    }
    if (validFiles.length === 0) return;

    // Always stage extraction/preview reference uploads in the user's personal space
    // so private reference images never leak into an active team's shared Asset Library.
    const uploadSpace = { spaceType: 'personal' as const, teamId: null };

    const entries = validFiles.map((file) => {
      const localId = `sref_${Date.now()}_${Math.random().toString(36).slice(2, 8)}`;
      const previewUrl = URL.createObjectURL(file);
      blobUrlsRef.current.add(previewUrl);
      const ctrl = new AbortController();
      uploadAbortsRef.current.set(localId, ctrl);
      const placeholder: UploadedStyleRefAsset = {
        localId,
        name: file.name,
        previewUrl,
        status: 'uploading',
      };
      return { file, placeholder, ctrl };
    });

    setUploadedRefs((prev) => [...prev, ...entries.map((e) => e.placeholder)]);

    await Promise.all(
      entries.map(async ({ file, placeholder: ph, ctrl }) => {
        try {
          const res = await uploadAssetFile(file, {
            ...uploadSpace,
            signal: ctrl.signal,
          });
          if (ctrl.signal.aborted) return;
          setUploadedRefs((prev) =>
            prev.map((item) =>
              item.localId === ph.localId
                ? {
                    ...item,
                    status: 'done',
                    assetId: res.id,
                    remoteThumbUrl: res.thumbnail_url || res.url,
                  }
                : item,
            ),
          );
        } catch (err) {
          if (
            ctrl.signal.aborted ||
            (err instanceof Error && err.name === 'AbortError') ||
            Boolean((err as { aborted?: boolean } | null)?.aborted)
          ) {
            return;
          }
          const msg = err instanceof Error ? err.message : '上传参考图失败';
          setUploadedRefs((prev) =>
            prev.map((item) =>
              item.localId === ph.localId
                ? { ...item, status: 'error', error: msg }
                : item,
            ),
          );
          showToast(msg, 'warning');
        } finally {
          if (uploadAbortsRef.current.get(ph.localId) === ctrl) {
            uploadAbortsRef.current.delete(ph.localId);
          }
        }
      }),
    );
  };

  const handleRemoveUploadedRef = (localId: string) => {
    const ctrl = uploadAbortsRef.current.get(localId);
    if (ctrl) {
      ctrl.abort();
      uploadAbortsRef.current.delete(localId);
    }
    const target = uploadedRefsRef.current.find((x) => x.localId === localId);
    if (target) {
      revokeTrackedBlobUrl(target.previewUrl);
    }
    setUploadedRefs((prev) => prev.filter((x) => x.localId !== localId));
  };

  const handleToggleCanvasNode = (nodeId: string) => {
    if (selectedNodeIds.includes(nodeId)) {
      setSelectedNodeIds((prev) => prev.filter((id) => id !== nodeId));
      return;
    }
    if (uploadedRefsRef.current.length + selectedNodeIds.length >= MAX_EXTRACT_IMAGES) {
      showToast(`最多可组合 ${MAX_EXTRACT_IMAGES} 项参考画面`, 'warning');
      return;
    }
    setSelectedNodeIds((prev) => (prev.includes(nodeId) ? prev : [...prev, nodeId]));
  };

  const handleKindChange = (nextKind: StyleCardKind) => {
    setKind(nextKind);
    if (nextKind === 'format') {
      setCategory('media_format');
    } else if (category === 'media_format') {
      setCategory('commercial_tvc');
    }
  };

  const handleExtractStyleDna = async () => {
    if (extracting || saving) return;
    if (activeUploadCount > 0) {
      showToast('参考样图正在上传中，请稍候再执行萃取', 'info');
      return;
    }
    const cleanHint = hintText.trim();
    if (completedAssetIds.length === 0 && selectedNodeIds.length === 0 && !cleanHint) {
      showToast('请至少上传 1 张样图、勾选画布节点，或填写品牌/光影补充说明', 'warning');
      return;
    }

    extractAbortRef.current?.abort();
    const ctrl = new AbortController();
    extractAbortRef.current = ctrl;
    setExtracting(true);
    setErrorMsg(null);
    try {
      const res = await extractStyleCardApi(
        {
          asset_ids: completedAssetIds,
          canvas_id: selectedNodeIds.length > 0 ? activeCanvasId || null : null,
          node_ids: selectedNodeIds,
          hint_text: cleanHint,
          preferred_kind: kind,
          auto_save: false,
          space_type: spaceType,
          team_id: spaceType === 'team' ? selectedTeamId || null : null,
        },
        { signal: ctrl.signal },
      );
      if (ctrl.signal.aborted || extractAbortRef.current !== ctrl) return;

      const d = res.draft;
      const resolvedKind: StyleCardKind = d.kind === 'format' ? 'format' : 'style';
      setKind(resolvedKind);
      setCategory(
        resolvedKind === 'format'
          ? 'media_format'
          : d.category && d.category !== 'media_format'
            ? d.category
            : 'commercial_tvc',
      );
      if (d.title) setTitle(d.title.slice(0, 120));
      setDefaultRatio(d.default_ratio || '');
      if (d.summary_l0) setSummaryL0(d.summary_l0.slice(0, 136));
      if (d.bible_medium_anchor) {
        setBibleMediumAnchor(d.bible_medium_anchor.slice(0, 80));
      }
      if (d.optical_and_color !== undefined) {
        setOpticalAndColor(d.optical_and_color.slice(0, 280));
      }
      if (d.camera_and_staging !== undefined) {
        setCameraAndStaging(d.camera_and_staging.slice(0, 280));
      }
      if (d.pacing_and_sound !== undefined) {
        setPacingAndSound(d.pacing_and_sound.slice(0, 240));
      }
      if (d.safe_zones_and_specs !== undefined) {
        setSafeZonesAndSpecs(d.safe_zones_and_specs.slice(0, 260));
      }
      if (d.shot_prompt_formula !== undefined) {
        setShotPromptFormula(d.shot_prompt_formula.slice(0, 280));
      }
      if (d.positive_guardrails !== undefined) {
        setPositiveGuardrails(d.positive_guardrails.slice(0, 220));
      }
      if (Array.isArray(d.tags) && d.tags.length > 0) {
        setTagsText(d.tags.join('，'));
      }
      if (Array.isArray(d.aliases)) setAliases(d.aliases);
      if (Array.isArray(d.inspect_checklist)) setInspectChecklist(d.inspect_checklist);
      if (d.recommended_models) setRecommendedModels(d.recommended_models);

      showToast(
        res.source_image_count > 0
          ? `已从 ${res.source_image_count} 张参考画面萃取风格基因，可按需微调后保存`
          : '已生成结构化风格基因草稿，可按需微调后保存',
        'success',
      );
    } catch (err) {
      if (
        ctrl.signal.aborted ||
        extractAbortRef.current !== ctrl ||
        (err instanceof Error && err.name === 'AbortError') ||
        Boolean((err as { aborted?: boolean } | null)?.aborted)
      ) {
        return;
      }
      const msg = err instanceof Error ? err.message : 'AI 萃取风格基因失败';
      setErrorMsg(msg);
      showToast(msg, 'warning');
    } finally {
      if (extractAbortRef.current === ctrl) {
        extractAbortRef.current = null;
        setExtracting(false);
      }
    }
  };

  const parsedTags = useMemo(() => parseTagsInput(tagsText), [tagsText]);

  const handleSave = async () => {
    if (saving || extracting) return;
    if (activeUploadCount > 0) {
      showToast('参考样图正在上传中，请稍候保存', 'info');
      return;
    }
    const cleanTitle = title.trim();
    if (cleanTitle.length < 2) {
      const msg = '风格标题至少需要 2 个字符';
      setErrorMsg(msg);
      showToast(msg, 'warning');
      return;
    }
    const cleanAnchor = bibleMediumAnchor.trim();
    if (cleanAnchor.length < 4) {
      const msg = '风格描述至少需要 4 个字符（不超过 80 字）';
      setErrorMsg(msg);
      showToast(msg, 'warning');
      return;
    }
    if (kind === 'format' && safeZonesAndSpecs.trim().length < 10) {
      const msg = '「体裁与展示媒介」卡需填写至少 10 字的版式重心与负空间留白规范';
      setErrorMsg(msg);
      showToast(msg, 'warning');
      return;
    }
    if (spaceType === 'team' && !selectedTeamId) {
      const msg = '请选择要共享到的目标团队';
      setErrorMsg(msg);
      showToast(msg, 'warning');
      return;
    }

    setSaving(true);
    setErrorMsg(null);
    const effCategory: StyleCardCategory =
      kind === 'format'
        ? 'media_format'
        : category === 'media_format'
          ? 'commercial_tvc'
          : category;

    try {
      let saved: StyleCardItem;
      if (mode === 'edit' && initialCard) {
        saved = await updateStyleCardApi(initialCard.style_id, {
          space_type: spaceType,
          team_id: spaceType === 'team' ? selectedTeamId : null,
          kind,
          category: effCategory,
          title: cleanTitle,
          tags: parsedTags,
          aliases,
          summary_l0: summaryL0.trim(),
          default_ratio: defaultRatio || null,
          bible_medium_anchor: cleanAnchor.slice(0, 80),
          optical_and_color: opticalAndColor.trim(),
          camera_and_staging: cameraAndStaging.trim(),
          pacing_and_sound: pacingAndSound.trim(),
          safe_zones_and_specs: safeZonesAndSpecs.trim(),
          shot_prompt_formula: shotPromptFormula.trim(),
          positive_guardrails: positiveGuardrails.trim(),
          ...(recommendedModels ? { recommended_models: recommendedModels } : {}),
          ...(inspectChecklist.length > 0 ? { inspect_checklist: inspectChecklist } : {}),
          ...(hasNewPreviewRefs
            ? {
                preview_asset_ids: completedAssetIds.slice(0, 4),
                preview_canvas_id:
                  selectedNodeIds.length > 0 ? activeCanvasId || null : null,
                preview_node_ids: selectedNodeIds.slice(0, 4),
              }
            : clearExistingPreviews
              ? {
                  preview_asset_ids: [],
                  preview_node_ids: [],
                }
              : {}),
        });
      } else {
        saved = await createStyleCardApi({
          space_type: spaceType,
          team_id: spaceType === 'team' ? selectedTeamId : null,
          kind,
          category: effCategory,
          title: cleanTitle,
          tags: parsedTags,
          aliases,
          summary_l0: summaryL0.trim(),
          default_ratio: defaultRatio || null,
          bible_medium_anchor: cleanAnchor.slice(0, 80),
          optical_and_color: opticalAndColor.trim(),
          camera_and_staging: cameraAndStaging.trim(),
          pacing_and_sound: pacingAndSound.trim(),
          safe_zones_and_specs: safeZonesAndSpecs.trim(),
          shot_prompt_formula: shotPromptFormula.trim(),
          positive_guardrails: positiveGuardrails.trim(),
          ...(recommendedModels ? { recommended_models: recommendedModels } : {}),
          ...(inspectChecklist.length > 0 ? { inspect_checklist: inspectChecklist } : {}),
          ...(mode === 'fork' && initialCard
            ? {
                forked_from_style_id: initialCard.style_id,
                ...(clearExistingPreviews && !hasNewPreviewRefs
                  ? { inherit_fork_previews: false }
                  : {}),
              }
            : {}),
          ...(hasNewPreviewRefs
            ? {
                preview_asset_ids: completedAssetIds.slice(0, 4),
                preview_canvas_id:
                  selectedNodeIds.length > 0 ? activeCanvasId || null : null,
                preview_node_ids: selectedNodeIds.slice(0, 4),
              }
            : {}),
        });
      }

      useRuntimeStore.getState().bumpLibraryRefresh('styles');
      showToast(
        mode === 'edit'
          ? `已更新风格卡「${saved.title}」`
          : mode === 'fork'
            ? `已基于副本创建定制风格卡「${saved.title}」`
            : `已创建风格卡「${saved.title}」`,
        'success',
      );
      onSaved(saved);
      onClose();
    } catch (err) {
      if (
        (err instanceof Error && err.name === 'AbortError') ||
        Boolean((err as { aborted?: boolean } | null)?.aborted)
      ) {
        return;
      }
      const msg = err instanceof Error ? err.message : '保存风格卡失败';
      setErrorMsg(msg);
      showToast(msg, 'warning');
    } finally {
      setSaving(false);
    }
  };

  const modalTitle =
    mode === 'edit'
      ? '编辑导演与美术风格卡'
      : mode === 'fork'
        ? `复制定制 · ${initialCard?.title || '风格卡'}`
        : 'AI 萃取 / 新建风格知识卡';

  const modalSubtitle =
    mode === 'fork'
      ? '官方内置卡保持只读纯净；你可以基于其参数自由微调或结合参考图二次萃取，保存为个人或团队专属规范。'
      : '写下名称和想要的风格即可保存。用 # 引用只影响本轮，设为画布基调才会影响后续创作。';

  return (
    <Dialog
      open={open}
      onClose={onClose}
      title={modalTitle}
      subtitle={modalSubtitle}
      maxWidthClass="max-w-[680px]"
      bodyClassName="px-6 py-4 space-y-4"
      zIndex={LAYERS.MODAL}
      disableClose={saving || extracting}
      footer={
        <div className="flex w-full items-center justify-between gap-3">
          <div className="min-w-0 flex-1 text-[11px] text-fg-faint truncate">
            {spaceType === 'team'
              ? '保存后团队成员均可在风格库浏览并在创作中引用'
              : '仅你本人可见，随时可在画布设为基调或单轮引用'}
          </div>
          <div className="flex shrink-0 items-center gap-2">
            <Button
              variant="secondary"
              disabled={saving || extracting}
              onClick={onClose}
            >
              取消
            </Button>
            <Button
              variant="primary"
              loading={saving}
              disabled={
                saving ||
                extracting ||
                activeUploadCount > 0 ||
                title.trim().length < 2 ||
                bibleMediumAnchor.trim().length < 4
              }
              onClick={() => void handleSave()}
            >
              {mode === 'edit' ? '保存修改' : '保存风格卡'}
            </Button>
          </div>
        </div>
      }
    >
      <input
        ref={fileInputRef}
        type="file"
        multiple
        accept="image/*"
        className="hidden"
        onChange={(e) => {
          const files = Array.from(e.target.files ?? []);
          if (files.length > 0) {
            void handleUploadFiles(files);
          }
          e.target.value = '';
        }}
      />

      {errorMsg && (
        <div className="rounded-[10px] border border-danger/30 bg-danger/10 px-3 py-2 text-[12px] text-danger">
          {errorMsg}
        </div>
      )}

      <details className="space-y-2">
      <summary className="cursor-pointer text-[13px] text-fg-muted">
        可选 · 从参考图或文字提取风格（调用模型，可能产生费用）
        {totalRefCount > 0 && ` · ${totalRefCount} 张参考图`}
      </summary>
      <div className="rounded-[14px] border border-accent/25 bg-accent-soft/25 p-3.5 space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-1.5 text-[13px] font-semibold text-fg">
            <Sparkles className="h-3.5 w-3.5 text-accent" />
            <span>AI 多模态风格基因萃取</span>
            <Badge tone="neutral">
              {totalRefCount}/{MAX_EXTRACT_IMAGES} 参考图
            </Badge>
          </div>

          <div className="flex flex-wrap items-center gap-1.5">
            <Button
              variant="secondary"
              size="sm"
              disabled={extracting || saving || remainingRefSlots <= 0}
              icon={<ImagePlus className="h-3.5 w-3.5" />}
              onClick={() => fileInputRef.current?.click()}
            >
              上传参考图
            </Button>
            {eligibleCanvasNodes.length > 0 && (
              <Button
                variant={showCanvasPicker ? 'secondary' : 'ghost'}
                size="sm"
                disabled={extracting || saving}
                onClick={() => setShowCanvasPicker((v) => !v)}
              >
                {showCanvasPicker
                  ? '收起画布节点'
                  : `从当前画布选 (${eligibleCanvasNodes.length})`}
              </Button>
            )}
          </div>
        </div>

        {/* Selected Uploaded Thumbnails & Canvas Node Thumbnails */}
        {(uploadedRefs.length > 0 || selectedNodeIds.length > 0) && (
          <div className="flex flex-wrap items-center gap-2">
            {uploadedRefs.map((ref) => (
              <div
                key={ref.localId}
                title={ref.error ? `${ref.name}: ${ref.error}` : ref.name}
                className={`group relative h-14 w-14 overflow-hidden rounded-[8px] border bg-panel ${
                  ref.status === 'error' ? 'border-danger' : 'border-line-strong'
                }`}
              >
                <img
                  src={ref.previewUrl}
                  alt={ref.name}
                  className="h-full w-full object-cover"
                />
                {ref.status === 'uploading' && (
                  <div className="absolute inset-0 flex items-center justify-center bg-black/45">
                    <Loader2 className="h-3.5 w-3.5 animate-spin text-white" />
                  </div>
                )}
                <span className="pointer-events-none absolute inset-x-0 bottom-0 truncate bg-black/65 px-1 py-0.5 text-[9px] leading-tight text-white">
                  {ref.name}
                </span>
                <button
                  type="button"
                  disabled={extracting || saving}
                  onClick={() => handleRemoveUploadedRef(ref.localId)}
                  aria-label="移除参考图"
                  className="absolute top-1 right-1 flex h-4 w-4 items-center justify-center rounded-full bg-black/65 text-white opacity-85 transition-opacity hover:bg-danger hover:opacity-100 cursor-pointer"
                >
                  <X className="h-2.5 w-2.5" />
                </button>
              </div>
            ))}

            {selectedNodeIds.map((nid) => {
              const found = eligibleCanvasNodes.find((n) => n.id === nid);
              if (!found) return null;
              return (
                <div
                  key={nid}
                  title={`画布节点：${found.title}`}
                  className="group relative h-14 w-14 overflow-hidden rounded-[8px] border border-accent/45 bg-panel ring-1 ring-accent-ring"
                >
                  <MediaThumbPreview
                    url={found.thumbUrl}
                    modality="image"
                    alt={found.title}
                    className="h-full w-full object-cover"
                  />
                  <span className="pointer-events-none absolute inset-x-0 bottom-0 truncate bg-black/65 px-1 py-0.5 text-[9px] leading-tight text-white">
                    {found.title}
                  </span>
                  <button
                    type="button"
                    disabled={extracting || saving}
                    onClick={() => handleToggleCanvasNode(nid)}
                    aria-label="取消选择该节点"
                    className="absolute top-1 right-1 flex h-4 w-4 items-center justify-center rounded-full bg-black/65 text-white opacity-85 transition-opacity hover:bg-danger hover:opacity-100 cursor-pointer"
                  >
                    <X className="h-2.5 w-2.5" />
                  </button>
                </div>
              );
            })}
          </div>
        )}

        {/* Optional Canvas Visual Node Picker */}
        {showCanvasPicker && eligibleCanvasNodes.length > 0 && (
          <div className="rounded-[10px] border border-line bg-panel/90 p-2.5">
            <div className="mb-1.5 text-[11px] font-medium text-fg-muted">
              点击勾选当前画布中的代表画面节点（支持图像与已生成封面的视频节点）：
            </div>
            <div className="grid max-h-36 grid-cols-4 gap-2 overflow-y-auto pr-1 sm:grid-cols-6">
              {eligibleCanvasNodes.map((nd) => {
                const picked = selectedNodeIds.includes(nd.id);
                return (
                  <button
                    key={nd.id}
                    type="button"
                    title={nd.title}
                    onClick={() => handleToggleCanvasNode(nd.id)}
                    className={`group relative flex flex-col overflow-hidden rounded-[8px] border text-left transition-all cursor-pointer ${
                      picked
                        ? 'border-accent ring-2 ring-accent-ring'
                        : 'border-line hover:border-line-strong'
                    }`}
                  >
                    <MediaThumbPreview
                      url={nd.thumbUrl}
                      modality="image"
                      alt={nd.title}
                      className="h-14 w-full object-cover"
                    />
                    <span
                      className={`absolute top-1 right-1 flex h-4 w-4 items-center justify-center rounded-full border ${
                        picked
                          ? 'border-accent bg-accent text-white'
                          : 'border-white/70 bg-black/40 text-transparent'
                      }`}
                    >
                      <Check className="h-2.5 w-2.5" strokeWidth={2.5} />
                    </span>
                    <div
                      title={nd.title}
                      className="flex min-w-0 items-center gap-1 bg-panel px-1.5 py-1 text-[10px] leading-tight text-fg"
                    >
                      {nd.modality === 'video' ? (
                        <Video className="h-2.5 w-2.5 shrink-0 text-fg-faint" />
                      ) : (
                        <ImageIcon className="h-2.5 w-2.5 shrink-0 text-fg-faint" />
                      )}
                      <span className="min-w-0 flex-1 truncate">{nd.title}</span>
                    </div>
                  </button>
                );
              })}
            </div>
          </div>
        )}

        <div className="space-y-2">
          <Textarea
            rows={2}
            maxLength={1000}
            disabled={extracting || saving}
            value={hintText}
            onChange={(e) => setHintText(e.target.value)}
            placeholder="可选：补充品牌 VI 主辅色、灯光比、目标焦段或留白版式要求（不传图片也可直接用文字规范生成）..."
            className="!py-2 !text-[12px]"
          />

          <div className="flex items-center justify-between gap-2">
            <span className="text-[11px] text-fg-faint">
              自动过滤空泛水词与界面幻觉词，输出纯摄影光学与美术参数
            </span>
            <Button
              variant="primary"
              size="sm"
              loading={extracting}
              disabled={
                extracting ||
                saving ||
                activeUploadCount > 0 ||
                (completedAssetIds.length === 0 &&
                  selectedNodeIds.length === 0 &&
                  !hintText.trim())
              }
              icon={<Sparkles className="h-3.5 w-3.5" />}
              onClick={() => void handleExtractStyleDna()}
            >
              {extracting ? '正在萃取风格基因...' : '一键萃取风格基因'}
            </Button>
          </div>
        </div>
      </div>

      </details>

      {/* 2. 可编辑结构化字段 */}
      <div className="space-y-3.5">
        {/* Existing preview thumbnails notice when editing or forking */}
        {(mode === 'edit' || mode === 'fork') &&
          initialCard &&
          (initialCard.preview_image_urls?.length ?? 0) > 0 &&
          !hasNewPreviewRefs && (
            <div className="flex items-center justify-between gap-2 rounded-[10px] border border-line bg-panel px-3 py-2">
              <div className="flex min-w-0 flex-1 items-center gap-2">
                <div
                  className={`flex shrink-0 items-center gap-1.5 transition-opacity ${
                    clearExistingPreviews ? 'opacity-35 grayscale' : ''
                  }`}
                >
                  {initialCard.preview_image_urls.slice(0, 4).map((u, idx) => (
                    <MediaThumbPreview
                      key={`${initialCard.style_id}_prev_${idx}`}
                      url={u}
                      modality="image"
                      alt={initialCard.title}
                      className="h-9 w-9 rounded-[6px] border border-line object-cover"
                    />
                  ))}
                </div>
                <span className="min-w-0 text-[11px] text-fg-muted">
                  {clearExistingPreviews
                    ? mode === 'fork'
                      ? '保存时将不继承原卡预览缩略图'
                      : '保存时将清除已有的预览缩略图'
                    : mode === 'fork'
                      ? `默认继承原卡 ${initialCard.preview_image_urls.length} 张预览缩略图（上方重新上传/勾选参考图将自动替换）`
                      : `当前已保存 ${initialCard.preview_image_urls.length} 张预览缩略图（上方重新上传/勾选参考图将自动更新）`}
                </span>
              </div>
              <button
                type="button"
                disabled={saving || extracting}
                onClick={() => setClearExistingPreviews((v) => !v)}
                className={`shrink-0 rounded-[6px] border px-2 py-1 text-[11px] font-medium transition-colors disabled:opacity-45 cursor-pointer ${
                  clearExistingPreviews
                    ? 'border-accent/35 bg-accent-soft text-accent hover:border-accent/55'
                    : 'border-line bg-control/75 text-fg-muted hover:border-line-strong hover:text-fg'
                }`}
              >
                {clearExistingPreviews ? '恢复保留' : '清除已有缩略图'}
              </button>
            </div>
          )}

        {/* Row 1: Space Type + Team Selector & Card Kind */}
        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
          <div className="space-y-1.5">
            <label className="block text-[12px] font-medium text-fg-muted">
              归属空间
            </label>
            <SegmentedControl<'personal' | 'team'>
              fullWidth
              size="sm"
              value={spaceType}
              onChange={(next) => {
                setSpaceType(next);
                if (next === 'team' && !selectedTeamId && defaultTeamId) {
                  setSelectedTeamId(defaultTeamId);
                }
              }}
              options={[
                {
                  value: 'personal',
                  label: '个人私有',
                  icon: <User className="h-3 w-3 shrink-0" />,
                },
                {
                  value: 'team',
                  label: '团队共享',
                  icon: <Users className="h-3 w-3 shrink-0" />,
                  disabled: teams.length === 0,
                  title:
                    teams.length === 0
                      ? '加入或创建团队后可共享到团队风格库'
                      : undefined,
                },
              ]}
            />
            {spaceType === 'team' && teams.length > 0 && (
              <select
                value={selectedTeamId}
                onChange={(e) => setSelectedTeamId(e.target.value)}
                disabled={saving || extracting}
                className="mt-1.5 h-8 w-full rounded-[10px] border border-line bg-control/65 px-2.5 text-[12px] text-fg outline-none focus:border-accent/65 focus:bg-panel"
              >
                {teams.map((tm) => (
                  <option key={tm.id} value={tm.id}>
                    团队：{tm.name}
                  </option>
                ))}
              </select>
            )}
          </div>

          <div className="space-y-1.5">
            <label className="block text-[12px] font-medium text-fg-muted">
              知识卡维度
            </label>
            <SegmentedControl<StyleCardKind>
              fullWidth
              size="sm"
              value={kind}
              onChange={handleKindChange}
              options={[
                {
                  value: 'style',
                  label: '视觉美学风格',
                  icon: <Palette className="h-3 w-3 shrink-0" />,
                },
                {
                  value: 'format',
                  label: '体裁与展示媒介',
                },
              ]}
            />
          </div>
        </div>

        {/* Row 2: Title, Category, Default Ratio */}
        <div className="grid grid-cols-1 gap-3 sm:grid-cols-12">
          <div className="space-y-1 sm:col-span-6">
            <label className="block text-[12px] font-medium text-fg-muted">
              卡片标题 <span className="text-danger">*</span>
            </label>
            <Input
              value={title}
              maxLength={120}
              disabled={saving || extracting}
              onChange={(e) => setTitle(e.target.value)}
              placeholder="例如，雨夜车站"
              className="!text-[12px]"
            />
          </div>

          <div className="space-y-1 sm:col-span-3">
            <label className="block text-[12px] font-medium text-fg-muted">
              所属分类
            </label>
            {kind === 'format' ? (
              <div className="flex h-8 items-center rounded-[10px] border border-line bg-control/45 px-2.5 text-[12px] text-fg-muted">
                剧作体裁与展示媒介
              </div>
            ) : (
              <select
                value={category}
                onChange={(e) => setCategory(e.target.value as StyleCardCategory)}
                disabled={saving || extracting}
                className="h-8 w-full rounded-[10px] border border-line bg-control/65 px-2 text-[12px] text-fg outline-none focus:border-accent/65 focus:bg-panel"
              >
                {STYLE_CATEGORY_OPTIONS.map((opt) => (
                  <option key={opt.id} value={opt.id}>
                    {opt.label}
                  </option>
                ))}
              </select>
            )}
          </div>

          <div className="space-y-1 sm:col-span-3">
            <label className="block text-[12px] font-medium text-fg-muted">
              默认推荐画幅
            </label>
            <select
              value={defaultRatio}
              onChange={(e) => setDefaultRatio(e.target.value)}
              disabled={saving || extracting}
              className="h-8 w-full rounded-[10px] border border-line bg-control/65 px-2 text-[12px] text-fg outline-none focus:border-accent/65 focus:bg-panel"
            >
              {RATIO_OPTIONS.map((opt) => (
                <option key={opt.value || 'none'} value={opt.value}>
                  {opt.label}
                </option>
              ))}
            </select>
          </div>
        </div>

        {/* Row 3: Summary L0 & Bible Medium Anchor */}
        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
          <div className="space-y-1">
            <div className="flex items-center justify-between text-[12px]">
              <label className="font-medium text-fg-muted">一句话摘要（可选）</label>
              <span className="text-[11px] text-fg-faint tabular-nums">
                {summaryL0.length}/136
              </span>
            </div>
            <Textarea
              rows={3}
              maxLength={136}
              disabled={saving || extracting}
              value={summaryL0}
              onChange={(e) => setSummaryL0(e.target.value)}
              placeholder="在卡片列表中看到的简介"
              className="min-h-[72px] resize-y !px-3 !py-2 !text-[12px]"
            />
          </div>

          <div className="space-y-1">
            <div className="flex items-center justify-between text-[12px]">
              <label className="font-medium text-fg-muted">
                想要的风格（4–80 字） <span className="text-danger">*</span>
              </label>
              <span
                className={`text-[11px] tabular-nums ${
                  bibleMediumAnchor.length > 75 ? 'text-warn' : 'text-fg-faint'
                }`}
              >
                {bibleMediumAnchor.length}/80
              </span>
            </div>
            <Textarea
              rows={3}
              maxLength={80}
              disabled={saving || extracting}
              value={bibleMediumAnchor}
              onChange={(e) => setBibleMediumAnchor(e.target.value.slice(0, 80))}
              placeholder="例如，冷蓝基调和一盏暖灯，安静的雨夜"
              className="min-h-[72px] resize-y !px-3 !py-2 !text-[12px]"
            />
          </div>
        </div>

          <div className="space-y-1">
            <label className="block text-[12px] font-medium text-fg-muted">
              要保留或避免的细节
            </label>
            <Textarea
              rows={3}
              maxLength={220}
              disabled={saving || extracting}
              value={positiveGuardrails}
              onChange={(e) => setPositiveGuardrails(e.target.value)}
              placeholder="保持自然皮肤毛孔与真实织物纹理，高光平滑衰减不过曝，画面四周干净无杂乱字样..."
              className="min-h-[76px] resize-y !px-3 !py-2 !text-[12px]"
            />
          </div>
        <div className="rounded-xl bg-control p-3 text-xs leading-relaxed text-fg-muted">
          <strong className="block text-fg">{title || '风格预览'}</strong>
          {bibleMediumAnchor || '示例 · 冷蓝基调和一盏暖灯'}
          {positiveGuardrails && <p>{positiveGuardrails}</p>}
        </div>
        <details key={kind} open={kind === 'format' || mode === 'edit'} className="space-y-3">
          <summary className="cursor-pointer text-sm font-medium text-fg">专业参数 · 色彩、镜头、声音与版式</summary>
        {/* Row 4: Optical & Color + Camera & Staging */}
        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
          <div className="space-y-1">
            <label className="block text-[12px] font-medium text-fg-muted">
              色板光影（色温光比 / 材质反光）
            </label>
            <Textarea
              rows={3}
              maxLength={280}
              disabled={saving || extracting}
              value={opticalAndColor}
              onChange={(e) => setOpticalAndColor(e.target.value)}
              placeholder="如：70% 深曜黑底色 + 20% 暖琥珀侧逆轮廓光 + 10% 冷银高光，柔光箱漫射渐变..."
              className="min-h-[84px] resize-y !px-3 !py-2 !text-[12px]"
            />
          </div>

          <div className="space-y-1">
            <label className="block text-[12px] font-medium text-fg-muted">
              镜头调度（焦段构图 / 主导运镜）
            </label>
            <Textarea
              rows={3}
              maxLength={280}
              disabled={saving || extracting}
              value={cameraAndStaging}
              onChange={(e) => setCameraAndStaging(e.target.value)}
              placeholder="如：85mm~100mm 微距浅景深，前景虚化遮挡，单镜极慢速轨道横移或推近..."
              className="min-h-[84px] resize-y !px-3 !py-2 !text-[12px]"
            />
          </div>
        </div>

        {/* Row 5: Pacing & Sound + Safe Zones & Specs */}
        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
          <div className="space-y-1">
            <label className="block text-[12px] font-medium text-fg-muted">
              剪辑节拍与声效配乐
            </label>
            <Textarea
              rows={3}
              maxLength={240}
              disabled={saving || extracting}
              value={pacingAndSound}
              onChange={(e) => setPacingAndSound(e.target.value)}
              placeholder="如：单镜 3~5 秒呼吸感慢切，低频环境氛围音配合细腻物理材质同期声..."
              className="min-h-[76px] resize-y !px-3 !py-2 !text-[12px]"
            />
          </div>

          <div className="space-y-1">
            <label className="block text-[12px] font-medium text-fg-muted">
              版式重心与负空间留白{' '}
              {kind === 'format' && <span className="text-danger">*</span>}
            </label>
            <Textarea
              rows={3}
              maxLength={260}
              disabled={saving || extracting}
              value={safeZonesAndSpecs}
              onChange={(e) => setSafeZonesAndSpecs(e.target.value)}
              placeholder="纯几何构图重心与边缘柔焦净空留白规范（切勿写软件界面图标词）..."
              className="min-h-[76px] resize-y !px-3 !py-2 !text-[12px]"
            />
          </div>
        </div>

        {/* Row 6: Shot Prompt Formula + Positive Guardrails */}
        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
          <div className="space-y-1">
            <label className="block text-[12px] font-medium text-fg-muted">
              单镜正向提示词组装公式
            </label>
            <Textarea
              rows={3}
              maxLength={280}
              disabled={saving || extracting}
              value={shotPromptFormula}
              onChange={(e) => setShotPromptFormula(e.target.value)}
              placeholder="[景别焦段] + [主体材质与动作] + [主光与轮廓光几何] + [背景空间层次] + [单一运镜]"
              className="min-h-[76px] resize-y !px-3 !py-2 !text-[12px]"
            />
          </div>


        </div>

        </details>
        {/* Row 7: Tags */}
        <div className="space-y-1">
          <div className="flex items-center justify-between text-[12px]">
            <label className="font-medium text-fg-muted">检索标签（逗号分隔）</label>
            <span className="text-[11px] text-fg-faint tabular-nums">
              {parsedTags.length}/16
            </span>
          </div>
          <Input
            value={tagsText}
            disabled={saving || extracting}
            onChange={(e) => setTagsText(e.target.value)}
            placeholder="如：黑金奢品，微距光学，商业TVC，柔光漫射"
            className="!text-[12px]"
          />
          {parsedTags.length > 0 && (
            <div className="flex flex-wrap items-center gap-1 pt-0.5">
              {parsedTags.map((tg, idx) => (
                <span
                  key={`st_tag_${idx}`}
                  className="rounded-[5px] border border-accent/25 bg-accent-soft/60 px-1.5 py-0.5 text-[10px] font-medium text-accent"
                >
                  #{tg}
                </span>
              ))}
            </div>
          )}
        </div>
      </div>
    </Dialog>
  );
}
