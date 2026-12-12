import { useEffect, useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import {
  Bookmark,
  Check,
  CheckSquare,
  Copy,
  Download,
  FileText,
  Folder,
  FolderPlus,
  History,
  LayoutTemplate,
  Music,
  Pencil,
  Search,
  Trash2,
  Upload,
  Users,
  X,
} from 'lucide-react';
import {
  batchDeleteAssetsApi,
  batchDeleteTemplatesApi,
  createAssetFolderApi,
  deleteAssetApi,
  deleteAssetFolderApi,
  deleteTemplateApi,
  downloadBatchZipApi,
  duplicateAssetApi,
  fetchAssetFoldersApi,
  fetchAssetsApi,
  fetchTemplatesApi,
  updateAssetApi,
  updateTemplateApi,
  uploadAssetFile,
} from '@/api';
import { ConfirmDialogModal } from '@/components/common/ConfirmDialogModal';
import { MediaThumbPreview } from '@/components/common/MediaThumbPreview';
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
import { useAuthStore } from '@/store/useAuthStore';
import { useCanvasStore } from '@/store/useCanvasStore';
import { useRuntimeStore, type LibraryTab } from '@/store/useRuntimeStore';
import { useTeamStore } from '@/store/useTeamStore';
import type {
  AssetItem,
  NodeModality,
  SpaceType,
  WorkflowTemplateItem,
  WorkflowTemplateNodeSpec,
} from '@/types/canvas';

type TemplateScopeFilter = 'all' | 'mine' | 'team';

type PendingLibraryAction =
  | {
      kind: 'template' | 'asset' | 'history_item' | 'asset_folder' | 'move_asset_team';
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

const MODALITY_DOT_VAR: Record<string, string> = {
  image: 'var(--lm-mod-image)',
  video: 'var(--lm-mod-video)',
  audio: 'var(--lm-mod-audio)',
  text: 'var(--lm-mod-text)',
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
  const assetDrawerOpen = useRuntimeStore((s) => s.assetDrawerOpen);
  const setAssetDrawerOpen = useRuntimeStore((s) => s.setAssetDrawerOpen);
  const sidebarCollapsed = useRuntimeStore((s) => s.sidebarCollapsed);
  const sidebarWidth = useRuntimeStore((s) => s.sidebarWidth);
  const activeTab = useRuntimeStore((s) => s.libraryTab);
  const libraryRefreshTicks = useRuntimeStore((s) => s.libraryRefreshTicks);
  const openLibraryDrawer = useRuntimeStore((s) => s.openLibraryDrawer);
  const setNodeRuntime = useRuntimeStore((s) => s.setNodeRuntime);
  const setComposerBanner = useRuntimeStore((s) => s.setComposerBanner);
  const showToast = useRuntimeStore((s) => s.showToast);

  const activeCanvasId = useCanvasStore((s) => s.activeCanvasId);
  const canEditActiveCanvas = useCanvasStore((s) => s.canEditActiveCanvas);
  const addNode = useCanvasStore((s) => s.addNode);
  const applyWorkflowTemplate = useCanvasStore((s) => s.applyWorkflowTemplate);

  const isAuthenticated = useAuthStore((s) => Boolean(s.token && s.user));
  const currentUserId = useAuthStore((s) => s.user?.id ?? null);
  const activeTeamId = useTeamStore((s) => s.activeTeamId);
  const teams = useTeamStore((s) => s.teams);
  const loadTeams = useTeamStore((s) => s.loadTeams);
  const effectiveTeamId =
    activeTeamId || teams.find((t) => t.is_default)?.id || teams[0]?.id || '';

  const [spaceScope, setSpaceScope] = useState<SpaceType>('personal');
  const [mediaFilter, setMediaFilter] = useState<string>('');
  const [searchKw, setSearchKw] = useState('');
  const [submittedSearchKw, setSubmittedSearchKw] = useState('');
  const [folders, setFolders] = useState<string[]>([]);
  const [activeFolder, setActiveFolder] = useState<string | null>(null);
  const [newFolderName, setNewFolderName] = useState('');
  const [addingFolder, setAddingFolder] = useState(false);

  // Assets, History & Templates state
  const [assets, setAssets] = useState<AssetItem[]>([]);
  const [historyProjectScope, setHistoryProjectScope] = useState<'current' | 'all'>('all');
  const [templates, setTemplates] = useState<WorkflowTemplateItem[]>([]);
  const [templateScope, setTemplateScope] = useState<TemplateScopeFilter>('all');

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
  const newFolderWrapRef = useRef<HTMLDivElement | null>(null);
  const creatingFolderRef = useRef(false);
  const cancellingFolderRef = useRef(false);
  const uploadInputRef = useRef<HTMLInputElement | null>(null);
  const reloadSeqRef = useRef(0);
  const submittedSearchKwRef = useRef(submittedSearchKw);
  submittedSearchKwRef.current = submittedSearchKw;
  const lastAssetsTickRef = useRef(libraryRefreshTicks.assets);
  const lastTemplatesTickRef = useRef(libraryRefreshTicks.templates);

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
        cancellingFolderRef.current = true;
        setAddingFolder(false);
        setNewFolderName('');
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
      useRuntimeStore
        .getState()
        .showToast(err instanceof Error ? err.message : '加载团队列表失败', 'warning');
    });
  }, [assetDrawerOpen, isAuthenticated, teams.length, loadTeams]);

  const reloadCurrentTab = async (overrideQuery?: string, opts?: { silent?: boolean }) => {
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
          fetchAssetFoldersApi(scope, scopedTeamId),
          fetchAssetsApi({
            mediaType: filter || undefined,
            spaceType: scope,
            teamId: scopedTeamId,
            folder,
            savedOnly: true,
            q: effectiveKw || undefined,
          }),
        ]);
        if (reqSeq !== reloadSeqRef.current) return;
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
          savedOnly: false,
          q: effectiveKw || undefined,
        });
        if (reqSeq !== reloadSeqRef.current) return;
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
        if (reqSeq !== reloadSeqRef.current) return;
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
      }
    } catch (err) {
      if (reqSeq !== reloadSeqRef.current) return;
      if (!silent) {
        const msg = err instanceof Error ? err.message : '加载列表失败，请重试';
        setLoadError(msg);
        showToast(msg, 'warning');
      }
    } finally {
      if (reqSeq === reloadSeqRef.current) {
        setLoading(false);
      }
    }
  };

  const reloadCurrentTabRef = useRef(reloadCurrentTab);
  reloadCurrentTabRef.current = reloadCurrentTab;

  useEffect(() => {
    if (!assetDrawerOpen) {
      reloadSeqRef.current += 1;
      setLoading(false);
      setLoadError(null);
      return;
    }
    setSelectedAssetIds([]);
    setSelectedTemplateIds([]);
    void reloadCurrentTab();
    return () => {
      reloadSeqRef.current += 1;
    };
  }, [
    assetDrawerOpen,
    activeTab,
    spaceScope,
    mediaFilter,
    activeFolder,
    historyProjectScope,
    templateScope,
    effectiveTeamId,
    activeCanvasId,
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

  const filteredTemplates = useMemo(() => {
    const kw = searchKw.trim().toLowerCase();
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
  }, [searchKw, templates]);

  const isTemplateDeletable = (tpl: WorkflowTemplateItem): boolean =>
    tpl.space_type !== 'public' &&
    Boolean(tpl.user_id && currentUserId && tpl.user_id === currentUserId);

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

  const submitNewFolder = async () => {
    if (creatingFolderRef.current || cancellingFolderRef.current) return;
    const trimmed = newFolderName.trim();
    if (!trimmed) {
      setAddingFolder(false);
      setNewFolderName('');
      return;
    }
    creatingFolderRef.current = true;
    await createAssetFolderApi(
      trimmed,
      spaceScope,
      spaceScope === 'team' ? effectiveTeamId || null : null,
    )
      .then((res) => {
        setFolders(res);
        setNewFolderName('');
        setAddingFolder(false);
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

  const insertAssetOntoCanvas = (item: AssetItem, offset = { dx: 0, dy: 0 }) => {
    if (!canEditActiveCanvas) {
      showToast('当前画布为只读浏览模式，申请编辑权限后可添加素材到画布', 'warning');
      return;
    }
    const mod: NodeModality =
      item.media_type === 'video'
        ? 'video'
        : item.media_type === 'audio'
          ? 'audio'
          : item.media_type === 'text'
            ? 'text'
            : 'image';
    const center = getViewportCenter();
    const nid = addNode(
      mod,
      { x: center.x + offset.dx, y: center.y + offset.dy },
      {
        title: item.title || '复用素材',
        executionMode: 'manual',
        prompt: item.prompt || '',
        output: {
          asset_id: item.id,
          text: item.text || undefined,
          url: item.url,
          thumbnail_url: item.thumbnail_url || item.url,
          ...(item.mime_type ? { mime_type: item.mime_type } : {}),
          active_version: 1,
          versions: [
            {
              version: 1,
              prompt: item.prompt || item.title,
              created_at: new Date().toISOString(),
              text: item.text || undefined,
              url: item.url,
              thumbnail_url: item.thumbnail_url || item.url,
              ...(item.mime_type ? { mime_type: item.mime_type } : {}),
            },
          ],
        },
      },
    );
    if (!nid) return;
    setNodeRuntime(nid, { status: 'done', progress: 100 });
  };

  const handleBatchApplyToCanvas = () => {
    if (!canEditActiveCanvas) {
      showToast('当前画布为只读浏览模式，申请编辑权限后可添加素材到画布', 'warning');
      return;
    }
    const picked = assets.filter((a) => selectedAssetIds.includes(a.id));
    if (picked.length === 0) return;
    picked.forEach((it, idx) => {
      insertAssetOntoCanvas(it, {
        dx: (idx % 3) * 290,
        dy: Math.floor(idx / 3) * 260,
      });
    });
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
      onKeyDown={(e) => {
        if (e.key !== 'Escape') e.stopPropagation();
      }}
      style={{
        zIndex: LAYERS.DOCK_DRAWER,
        left: leftPx,
        transformOrigin: 'left center',
      }}
      className={`fixed top-13 bottom-3 flex w-[368px] max-w-[calc(100vw-24px)] flex-col overflow-hidden rounded-[12px] border border-line-strong bg-elevated p-[18px] text-[12px] text-fg shadow-lm-lg transition-[opacity,transform,left] duration-180 ease-[cubic-bezier(0.2,0.8,0.2,1)] ${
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
            setSearchKw('');
            setSubmittedSearchKw('');
            submittedSearchKwRef.current = '';
            openLibraryDrawer(true, next);
          }}
          options={[
            { value: 'assets', label: '素材', icon: <Bookmark className="h-3 w-3 shrink-0" /> },
            {
              value: 'templates',
              label: '模板',
              icon: <LayoutTemplate className="h-3 w-3 shrink-0" />,
            },
            {
              value: 'history',
              label: '生成历史',
              icon: <History className="h-3 w-3 shrink-0" />,
            },
          ]}
        />

        <IconButton
          size="sm"
          onClick={() => openLibraryDrawer(false)}
          aria-label="关闭素材库"
          className="-mr-1"
        >
          <X className="h-4 w-4" />
        </IconButton>
      </div>

      {/* Personal / Team Scope Bar (for Assets) */}
      {activeTab === 'assets' && (
        <div className="mt-2.5 flex items-center justify-between gap-2">
          <SegmentedControl<SpaceType>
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
              { value: 'personal', label: '个人空间' },
              { value: 'team', label: '团队共享' },
            ]}
          />

          <Button
            variant="primary"
            size="sm"
            icon={<Upload className="h-3.5 w-3.5" />}
            onClick={() => uploadInputRef.current?.click()}
          >
            上传
          </Button>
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
              onChange={(e) => setSearchKw(e.target.value)}
              placeholder="搜索工作流模板名称、说明或提示词..."
              className="flex-1 bg-transparent text-[12px] text-fg placeholder:text-fg-faint outline-none"
            />
            {searchKw && (
              <button
                type="button"
                onClick={() => setSearchKw('')}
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
                  { id: 'all', label: '全部' },
                  { id: 'mine', label: '我的' },
                  { id: 'team', label: '团队' },
                ] as { id: TemplateScopeFilter; label: string }[]
              ).map((sc) => (
                <Chip
                  key={sc.id}
                  active={templateScope === sc.id}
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
              {multiSelectMode ? '取消多选' : '选择多项'}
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
              onChange={(e) => setSearchKw(e.target.value)}
              onKeyDown={(e) => {
                if (e.nativeEvent.isComposing || e.keyCode === 229) return;
                if (e.key === 'Enter') {
                  const nextKw = searchKw.trim();
                  setSubmittedSearchKw(nextKw);
                  submittedSearchKwRef.current = nextKw;
                  void reloadCurrentTab(nextKw);
                }
              }}
              placeholder="搜索标题或提示词关键词..."
              className="flex-1 bg-transparent text-[12px] text-fg placeholder:text-fg-faint outline-none"
            />
            {searchKw && (
              <button
                type="button"
                onClick={() => {
                  setSearchKw('');
                  setSubmittedSearchKw('');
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
            <div className="flex items-center justify-between gap-2">
              <div className="flex items-center gap-1.5">
                {(
                  [
                    { id: 'all', label: '所有项目' },
                    { id: 'current', label: '当前画布' },
                  ] as const
                ).map((sc) => (
                  <Chip
                    key={sc.id}
                    active={historyProjectScope === sc.id}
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
                {multiSelectMode ? '取消多选' : '选择多项'}
              </Button>
            </div>
          )}

          {activeTab === 'assets' && (
            <div className="flex items-start justify-between gap-2">
              <div className="flex min-w-0 flex-1 flex-wrap items-center gap-1.5">
                <Chip active={activeFolder === null} onClick={() => setActiveFolder(null)}>
                  全部目录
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
                        onClick={() => setActiveFolder(fld)}
                        className="inline-flex items-center gap-1 cursor-pointer"
                      >
                        <Folder className="h-3 w-3 shrink-0" />
                        <span className="max-w-[104px] truncate">{fld}</span>
                      </button>
                      <button
                        type="button"
                        title={`删除目录「${fld}」`}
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
                    className="inline-flex h-[26px] items-center gap-1 rounded-[6px] border border-accent bg-panel pr-1 pl-2"
                  >
                    <input
                      type="text"
                      autoFocus
                      value={newFolderName}
                      onChange={(e) => setNewFolderName(e.target.value)}
                      onBlur={() => {
                        if (cancellingFolderRef.current) {
                          cancellingFolderRef.current = false;
                          return;
                        }
                        if (creatingFolderRef.current) return;
                        setAddingFolder(false);
                        setNewFolderName('');
                      }}
                      onKeyDown={(e) => {
                        if (e.nativeEvent.isComposing || e.keyCode === 229) return;
                        if (e.key === 'Enter') {
                          e.preventDefault();
                          e.stopPropagation();
                          void submitNewFolder();
                        } else if (e.key === 'Escape') {
                          e.preventDefault();
                          e.stopPropagation();
                          cancellingFolderRef.current = true;
                          setAddingFolder(false);
                          setNewFolderName('');
                        }
                      }}
                      placeholder="目录名..."
                      className="w-20 bg-transparent text-[11px] text-fg placeholder:text-fg-faint outline-none"
                    />
                    {newFolderName.trim() && (
                      <button
                        type="button"
                        title="确认创建"
                        onMouseDown={(e) => {
                          e.preventDefault();
                          void submitNewFolder();
                        }}
                        className="flex h-4 w-4 items-center justify-center rounded-[4px] text-accent hover:bg-accent-soft cursor-pointer"
                      >
                        <Check className="h-2.5 w-2.5" />
                      </button>
                    )}
                    <button
                      type="button"
                      title="取消"
                      onMouseDown={(e) => {
                        e.preventDefault();
                        cancellingFolderRef.current = true;
                        setNewFolderName('');
                        setAddingFolder(false);
                      }}
                      className="flex h-4 w-4 items-center justify-center rounded-[4px] text-fg-faint hover:bg-hover hover:text-fg cursor-pointer"
                    >
                      <X className="h-2.5 w-2.5" />
                    </button>
                  </div>
                ) : (
                  <Chip
                    onClick={() => {
                      cancellingFolderRef.current = false;
                      setAddingFolder(true);
                    }}
                    className="px-2"
                  >
                    <FolderPlus className="h-3 w-3" />
                    <span>新目录</span>
                  </Chip>
                )}
              </div>

              <Button
                variant={multiSelectMode ? 'secondary' : 'ghost'}
                size="sm"
                icon={<CheckSquare className="h-3 w-3" />}
                onClick={toggleMultiSelectMode}
              >
                {multiSelectMode ? '取消多选' : '选择多项'}
              </Button>
            </div>
          )}

          {/* Modality Filter Chips with desaturated modality dots */}
          <div className="flex flex-wrap items-center gap-1">
            {[
              { k: '', l: '全部', dot: '' },
              { k: 'image', l: '图片', dot: 'var(--lm-mod-image)' },
              { k: 'video', l: '视频', dot: 'var(--lm-mod-video)' },
              { k: 'audio', l: '音频', dot: 'var(--lm-mod-audio)' },
              { k: 'text', l: '文本', dot: 'var(--lm-mod-text)' },
            ].map((tab) => (
              <Chip
                key={tab.k}
                active={mediaFilter === tab.k}
                onClick={() => setMediaFilter(tab.k)}
                className="px-2 text-[11px]"
              >
                {tab.dot && (
                  <span
                    style={{ backgroundColor: tab.dot }}
                    className="h-1.5 w-1.5 shrink-0 rounded-full"
                  />
                )}
                <span>{tab.l}</span>
              </Chip>
            ))}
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
          activeTab === 'templates' ? (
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
        ) : activeTab === 'templates' ? (
          filteredTemplates.length === 0 ? (
            <EmptyState
              icon={<LayoutTemplate className="h-5 w-5" />}
              title={searchKw.trim() ? '未找到匹配的工作流模板' : '暂无工作流模板'}
              description={
                searchKw.trim()
                  ? '请尝试更换搜索关键词，或切换上方模板范围。'
                  : '框选多个节点点击「存为模板」，或在编组工具栏保存常用工作流。'
              }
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
                          placeholder="模板说明（可选，Cmd/Ctrl+Enter 保存）..."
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
                                    ? 'border-accent bg-accent text-white'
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
                                      '当前画布为只读浏览模式，申请编辑权限后可添加素材到画布',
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
            title={activeTab === 'history' ? '暂无生成历史记录' : '素材库暂无内容'}
            description={
              activeTab === 'history'
                ? '画布节点生成完成后，历史产物会自动归档至此。'
                : '可在任意节点工具栏点击「保存到素材库」，或点击右上角直接上传。'
            }
            className="py-10"
          />
        ) : (
          <div className="grid grid-cols-2 gap-2.5">
            {assets.map((ast) => {
              const checked = selectedAssetIds.includes(ast.id);
              const canSelectThis = true;
              const modDot = MODALITY_DOT_VAR[ast.media_type] || 'var(--lm-mod-image)';
              return (
                <div
                  key={ast.id}
                  title={
                    !multiSelectMode && !canEditActiveCanvas
                      ? '当前画布为只读浏览模式，申请编辑权限后可添加素材到画布'
                      : multiSelectMode && ast.can_delete === false
                        ? '队友共享素材（支持批量下载与上画布，仅创建者可删除）'
                        : undefined
                  }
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
                  className={`group relative flex flex-col overflow-hidden rounded-[10px] border bg-panel text-left transition-colors ${
                    checked
                      ? 'border-accent ring-2 ring-accent-ring cursor-pointer'
                      : 'border-line hover:border-line-strong cursor-pointer'
                  }`}
                >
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

                  {multiSelectMode && canSelectThis && (
                    <span
                      className={`pointer-events-none absolute top-2 left-2 inline-flex h-5 w-5 items-center justify-center rounded-full border shadow-lm-sm transition-colors ${
                        checked
                          ? 'border-accent bg-accent text-white'
                          : 'border-white/75 bg-black/38 text-transparent backdrop-blur-xs'
                      }`}
                    >
                      <Check className="h-3 w-3" strokeWidth={2.6} />
                    </span>
                  )}

                  <div className="flex items-center gap-1.5 px-2.5 py-2">
                    <span
                      style={{ backgroundColor: modDot }}
                      className="h-1.5 w-1.5 shrink-0 rounded-full"
                    />
                    <span className="min-w-0 flex-1 truncate text-[12px] font-medium text-fg">
                      {ast.title}
                    </span>
                  </div>

                  {activeTab === 'assets' && !multiSelectMode && (
                    <div
                      onClick={(e) => e.stopPropagation()}
                      className="absolute top-1.5 right-1.5 hidden items-center gap-0.5 rounded-[8px] border border-line-strong bg-elevated/92 p-0.5 text-fg shadow-lm-sm backdrop-blur-sm group-hover:flex"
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
                      className="absolute top-1.5 right-1.5 hidden items-center gap-0.5 rounded-[8px] border border-line-strong bg-elevated/92 p-0.5 text-fg shadow-lm-sm backdrop-blur-sm group-hover:flex"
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
      {multiSelectMode && (
        <div className="mt-3 flex items-center justify-between gap-2 border-t border-line pt-2.5">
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
                      ? '当前画布为只读浏览模式，申请编辑权限后可添加素材到画布'
                      : undefined
                  }
                  onClick={handleBatchApplyToCanvas}
                  className="px-2.5"
                >
                  上画布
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
                      ? '当前画布为只读浏览模式，申请编辑权限后可添加素材到画布'
                      : undefined
                  }
                  onClick={handleBatchApplyToCanvas}
                  className="px-2.5"
                >
                  上画布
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
    </div>,
    document.body,
  );
}
