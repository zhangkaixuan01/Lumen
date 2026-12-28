import { useCopy } from '@/lib/localeText';
import {
  memo,
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from 'react';
import { createPortal } from 'react-dom';
import {
  ArrowRight,
  Brain,
  Check,
  ChevronDown,
  FolderOpen,
  Palette,
  Pencil,
  Plus,
  RotateCcw,
  Trash2,
  X,
} from 'lucide-react';
import { HelpTip } from '@/components/ui';
import { useEscapeLayer } from '@/hooks/useEscapeLayer';
import { fetchFolderDetailApi, updateFolderSettingsApi } from '@/lib/api';
import { LAYERS } from '@/lib/layers';
import {
  buildUpdatedProductionBible,
  countActiveProductionBibleFields,
  hasActiveProductionBible,
  PRODUCTION_BIBLE_RATIO_OPTIONS,
} from '@/lib/productionBible';
import { useAuthStore } from '@/store/useAuthStore';
import { useCanvasStore } from '@/store/useCanvasStore';
import {
  type MemorySavedBannerState,
  useRuntimeStore,
} from '@/store/useRuntimeStore';
import {
  applyUserMemoriesUpdate,
  bumpUserMemSeq,
  type MemoryListUpdater,
} from '@/store/userMemorySync';
import type {
  CanvasMemoryItem,
  MemoryCategory,
  MemoryScope,
  ProductionBibleData,
} from '@/types/canvas';

export { applyUserMemoriesUpdate, bumpUserMemSeq, type MemoryListUpdater };

export interface MemoryCategoryMeta {
  id: MemoryCategory;
  label: string;
  badgeClass: string;
}

export const MEMORY_CATEGORIES: MemoryCategoryMeta[] = [
  {
    id: 'general',
    label: '通用',
    badgeClass: 'bg-control text-fg-muted border border-line',
  },
  {
    id: 'style',
    label: '视觉画风',
    badgeClass: 'bg-accent-soft text-accent border border-accent/25',
  },
  {
    id: 'character',
    label: '角色/主体',
    badgeClass: 'bg-info/12 text-info border border-info/25',
  },
  {
    id: 'workflow',
    label: '协作习惯',
    badgeClass: 'bg-ok/12 text-ok border border-ok/25',
  },
  {
    id: 'constraint',
    label: '禁忌约束',
    badgeClass: 'bg-danger/12 text-danger border border-danger/25',
  },
];

export const MEMORY_FILTER_OPTIONS: {
  id: 'all' | MemoryCategory;
  label: string;
}[] = [
  { id: 'all', label: '全部' },
  { id: 'style', label: '视觉画风' },
  { id: 'character', label: '角色/主体' },
  { id: 'workflow', label: '协作习惯' },
  { id: 'constraint', label: '禁忌约束' },
  { id: 'general', label: '通用' },
];

const CATEGORY_MAP: Record<MemoryCategory, MemoryCategoryMeta> = {
  general: MEMORY_CATEGORIES[0],
  style: MEMORY_CATEGORIES[1],
  character: MEMORY_CATEGORIES[2],
  workflow: MEMORY_CATEGORIES[3],
  constraint: MEMORY_CATEGORIES[4],
};

export function normalizeMemoryCategory(raw?: string | null): MemoryCategory {
  if (
    raw === 'style' ||
    raw === 'character' ||
    raw === 'workflow' ||
    raw === 'constraint' ||
    raw === 'general'
  ) {
    return raw;
  }
  return 'general';
}

export function getMemoryCategoryMeta(category?: MemoryCategory): MemoryCategoryMeta {
  return CATEGORY_MAP[normalizeMemoryCategory(category)];
}

export function getMemoryScopeBannerLabel(scope?: MemoryScope): string {
  if (scope === 'user') return '已记入个人长期记忆';
  if (scope === 'project') return '已记入项目共享记忆';
  return '已记入本画布记忆';
}

function spliceOutSavedMemory(
  list: CanvasMemoryItem[],
  memoryId: string,
  replacedMemory?: CanvasMemoryItem | null,
): CanvasMemoryItem[] {
  const withoutSaved = list.filter((m) => m.id !== memoryId);
  if (replacedMemory && !withoutSaved.some((m) => m.id === replacedMemory.id)) {
    return [...withoutSaved, replacedMemory];
  }
  return withoutSaved;
}

export async function undoSavedMemory(
  bannerOrId: MemorySavedBannerState | string,
  fallbackScope?: MemoryScope,
): Promise<void> {
  const runtime = useRuntimeStore.getState();
  const currentBanner = runtime.memorySavedBanner;
  const banner: MemorySavedBannerState =
    typeof bannerOrId === 'string'
      ? currentBanner && currentBanner.memory.id === bannerOrId
        ? currentBanner
        : {
            memory: { id: bannerOrId, text: '', created_at: '' },
            scope: fallbackScope ?? 'canvas',
          }
      : bannerOrId;

  const effectiveScope = banner.scope ?? 'canvas';
  const memoryId = banner.memory.id;
  const replacedMemory = banner.replacedMemory ?? null;

  runtime.setMemorySavedBanner(null);

  if (effectiveScope === 'user') {
    await applyUserMemoriesUpdate(
      (prev) => spliceOutSavedMemory(prev, memoryId, replacedMemory),
      '撤销记忆失败',
    );
    return;
  }

  if (effectiveScope === 'project') {
    const cvs = useCanvasStore.getState();
    const fldId = banner.folderId ?? cvs.activeFolderId ?? cvs.workspaceFolder?.id ?? null;
    if (!fldId) return;
    if (!cvs.canEditActiveCanvas || (fldId === cvs.activeFolderId && !cvs.activeFolderCanEdit)) {
      runtime.showToast('当前为只读浏览模式，无法修改项目记忆', 'warning');
      return;
    }
    try {
      if (!(fldId in useCanvasStore.getState().folderMemoriesById)) {
        const detail = await fetchFolderDetailApi(fldId);
        if (detail.can_edit === false) {
          runtime.showToast('当前为只读浏览模式，无法修改项目记忆', 'warning');
          return;
        }
        const fetchedMems = Array.isArray(detail.settings?.memories)
          ? detail.settings.memories
          : [];
        await useCanvasStore
          .getState()
          .updateActiveFolderMemories(fldId, () =>
            spliceOutSavedMemory(fetchedMems, memoryId, replacedMemory),
          );
      } else {
        await useCanvasStore
          .getState()
          .updateActiveFolderMemories(fldId, (prev) =>
            spliceOutSavedMemory(prev, memoryId, replacedMemory),
          );
      }
    } catch (err) {
      runtime.showToast(err instanceof Error ? err.message : '撤销记忆失败', 'warning');
    }
    return;
  }

  const cvs = useCanvasStore.getState();
  const targetCanvasId = banner.canvasId ?? cvs.activeCanvasId;
  if (!targetCanvasId) return;
  if (targetCanvasId === cvs.activeCanvasId && !cvs.canEditActiveCanvas) {
    runtime.showToast('当前画布为只读浏览模式，无法修改画布记忆', 'warning');
    return;
  }
  await cvs.updateCanvasMemories(
    (prev) => spliceOutSavedMemory(prev, memoryId, replacedMemory),
    targetCanvasId,
  );
}

export function useUserMemoriesUpdater() {
  const user = useAuthStore((s) => s.user);
  const token = useAuthStore((s) => s.token);

  const userMemories = useMemo(
    () => user?.preferences?.memories ?? [],
    [user?.preferences?.memories],
  );

  const updateUserMemories = useCallback(
    async (nextOrUpdater: MemoryListUpdater) => {
      await applyUserMemoriesUpdate(nextOrUpdater, '保存个人记忆失败');
    },
    [],
  );

  return { user, token, userMemories, updateUserMemories };
}

function CompactMemorySwitch({
  checked,
  onChange,
}: {
  checked: boolean;
  onChange: (next: boolean) => void;
}) {
  return (
    <button
      type="button"
      role="switch"
      aria-checked={checked}
      title={checked ? '已启用 · 点击暂停' : '已暂停 · 点击恢复启用'}
      onClick={(e) => {
        e.stopPropagation();
        onChange(!checked);
      }}
      className={`relative inline-flex h-[18px] w-[32px] shrink-0 items-center rounded-full transition-colors duration-150 cursor-pointer ${
        checked ? 'bg-accent' : 'border border-line-strong bg-control'
      }`}
    >
      <span
        className={`inline-block h-[14px] w-[14px] rounded-full shadow-2xs transition-transform duration-150 ${
          checked ? 'translate-x-[16px] bg-accent-fg' : 'translate-x-[2px] bg-fg-muted'
        }`}
      />
    </button>
  );
}

export interface MemoryTierListEditorProps {
  memories: CanvasMemoryItem[];
  onChange: (nextOrUpdater: MemoryListUpdater) => Promise<void> | void;
  placeholder?: string;
  emptyTitle?: string;
  emptyHint?: string;
  compact?: boolean;
  readOnly?: boolean;
  maxListHeightClass?: string;
}

export function MemoryTierListEditor({
  memories,
  onChange,
  placeholder = '输入记忆内容（回车快速添加）...',
  emptyTitle = '暂无记忆条目',
  emptyHint,
  compact = false,
  readOnly = false,
  maxListHeightClass,
}: MemoryTierListEditorProps) {
  const [filterCat, setFilterCat] = useState<'all' | MemoryCategory>('all');
  const [newCategory, setNewCategory] = useState<MemoryCategory>('general');
  const [newText, setNewText] = useState('');
  const [catMenuOpen, setCatMenuOpen] = useState(false);

  const [editingId, setEditingId] = useState<string | null>(null);
  const [editText, setEditText] = useState('');
  const [editCategory, setEditCategory] = useState<MemoryCategory>('general');

  const catMenuWrapRef = useRef<HTMLDivElement | null>(null);
  const editInputRef = useRef<HTMLInputElement | null>(null);

  const showFilterBar = memories.length >= 3;
  const activeFilter = showFilterBar ? filterCat : 'all';

  const cancelEdit = useCallback(() => {
    setEditingId(null);
    setEditText('');
  }, []);

  useEscapeLayer(catMenuOpen, () => setCatMenuOpen(false), LAYERS.SETTINGS + 2);
  useEscapeLayer(Boolean(editingId), cancelEdit, LAYERS.SETTINGS + 1);

  useEffect(() => {
    if (!showFilterBar && filterCat !== 'all') {
      setFilterCat('all');
    }
  }, [showFilterBar, filterCat]);

  useEffect(() => {
    if (readOnly) {
      setEditingId(null);
      setEditText('');
      setCatMenuOpen(false);
    }
  }, [readOnly]);

  useEffect(() => {
    if (!catMenuOpen) return;
    const onDown = (e: PointerEvent) => {
      const tgt = e.target as Node | null;
      if (tgt && catMenuWrapRef.current && !catMenuWrapRef.current.contains(tgt)) {
        setCatMenuOpen(false);
      }
    };
    window.addEventListener('pointerdown', onDown, true);
    return () => {
      window.removeEventListener('pointerdown', onDown, true);
    };
  }, [catMenuOpen]);

  useEffect(() => {
    if (editingId && editInputRef.current) {
      const el = editInputRef.current;
      el.focus();
      const len = el.value.length;
      el.setSelectionRange(len, len);
    }
  }, [editingId]);

  const filteredMemories = useMemo(() => {
    if (activeFilter === 'all') return memories;
    return memories.filter(
      (m) => normalizeMemoryCategory(m.category) === activeFilter,
    );
  }, [memories, activeFilter]);

  const startEdit = (item: CanvasMemoryItem) => {
    if (readOnly) return;
    setEditingId(item.id);
    setEditText(item.text);
    setEditCategory(normalizeMemoryCategory(item.category));
  };

  const commitEdit = async (itemId: string) => {
    if (readOnly) {
      cancelEdit();
      return;
    }
    const clean = editText.trim().slice(0, 160);
    if (!clean) {
      cancelEdit();
      return;
    }
    const nowIso = new Date().toISOString();
    const targetCategory = editCategory;
    setEditingId(null);
    setEditText('');
    await onChange((prev) =>
      prev.map((m) =>
        m.id === itemId
          ? {
              ...m,
              text: clean,
              category: targetCategory,
              updated_at: nowIso,
            }
          : m,
      ),
    );
  };

  const handleToggleEnabled = async (itemId: string, nextEnabled: boolean) => {
    if (readOnly) return;
    const nowIso = new Date().toISOString();
    await onChange((prev) =>
      prev.map((m) =>
        m.id === itemId
          ? {
              ...m,
              enabled: nextEnabled,
              updated_at: nowIso,
            }
          : m,
      ),
    );
  };

  const handleDelete = async (itemId: string) => {
    if (readOnly) return;
    if (editingId === itemId) {
      cancelEdit();
    }
    await onChange((prev) => prev.filter((m) => m.id !== itemId));
  };

  const handleAdd = async () => {
    if (readOnly) return;
    const clean = newText.trim().slice(0, 160);
    if (!clean) return;
    const created: CanvasMemoryItem = {
      id: `mem_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 6)}`,
      text: clean,
      category: newCategory,
      enabled: true,
      created_at: new Date().toISOString(),
    };
    setNewText('');
    if (activeFilter !== 'all' && activeFilter !== newCategory) {
      setFilterCat('all');
    }
    await onChange((prev) => [...prev, created]);
  };

  const listMaxH =
    maxListHeightClass ?? (compact ? 'max-h-[248px]' : 'max-h-[340px]');
  const selectedNewCatMeta = getMemoryCategoryMeta(newCategory);

  return (
    <div className="flex flex-col">
      {/* Category Filter Chips (shown when >= 3 items) */}
      {showFilterBar && (
        <div className="mb-2.5 flex flex-wrap items-center gap-1">
          {MEMORY_FILTER_OPTIONS.map((opt) => {
            const isSelected = activeFilter === opt.id;
            const count =
              opt.id === 'all'
                ? memories.length
                : memories.filter(
                    (m) => normalizeMemoryCategory(m.category) === opt.id,
                  ).length;
            if (opt.id === 'general' && count === 0 && !isSelected) return null;
            return (
              <button
                key={opt.id}
                type="button"
                onClick={() => {
                  setFilterCat(opt.id);
                  if (opt.id !== 'all') {
                    setNewCategory(opt.id);
                  }
                }}
                className={`inline-flex items-center gap-1 rounded-[6px] border px-2 py-1 text-[11px] font-medium transition-colors cursor-pointer ${
                  isSelected
                    ? 'border-accent/40 bg-accent-soft text-accent'
                    : 'border-line bg-control text-fg-muted hover:border-line-strong hover:text-fg'
                }`}
              >
                <span>{opt.label}</span>
                {count > 0 && (
                  <span className="font-mono text-[11px] opacity-80 tabular-nums">
                    {count}
                  </span>
                )}
              </button>
            );
          })}
        </div>
      )}

      {/* Memory Items List */}
      <div className={`${listMaxH} space-y-1.5 overflow-y-auto pr-0.5`}>
        {memories.length === 0 ? (
          <div
            className={`rounded-[8px] border border-dashed border-line-strong text-center ${
              compact ? 'px-3 py-6' : 'px-4 py-9'
            }`}
          >
            <div className="text-[12px] font-medium text-fg-muted">{emptyTitle}</div>
            {emptyHint && (
              <div className="mt-1 text-[11px] text-fg-faint">{emptyHint}</div>
            )}
          </div>
        ) : filteredMemories.length === 0 ? (
          <div className="rounded-[8px] border border-dashed border-line-strong px-3 py-6 text-center text-[12px] text-fg-faint">
            <span>该分类下暂无记忆条目</span>
            <button
              type="button"
              onClick={() => setFilterCat('all')}
              className="ml-2 font-medium text-accent hover:underline cursor-pointer"
            >
              查看全部
            </button>
          </div>
        ) : (
          filteredMemories.map((item) => {
            const isEditing = editingId === item.id;
            const isEnabled = item.enabled !== false;
            const catMeta = getMemoryCategoryMeta(item.category);

            if (isEditing) {
              return (
                <div
                  key={item.id}
                  className="rounded-[8px] border border-accent bg-panel p-2.5 ring-2 ring-accent-ring"
                >
                  <div className="mb-2 flex flex-wrap items-center gap-1">
                    {MEMORY_CATEGORIES.map((cat) => {
                      const active = editCategory === cat.id;
                      return (
                        <button
                          key={cat.id}
                          type="button"
                          onClick={() => setEditCategory(cat.id)}
                          className={`rounded-[6px] border px-2 py-0.5 text-[11px] font-medium transition-colors cursor-pointer ${
                            active
                              ? 'border-accent/40 bg-accent-soft text-accent'
                              : 'border-line bg-control text-fg-muted hover:text-fg'
                          }`}
                        >
                          {cat.label}
                        </button>
                      );
                    })}
                  </div>

                  <div className="flex items-center gap-1.5">
                    <input
                      ref={editInputRef}
                      value={editText}
                      maxLength={160}
                      onChange={(e) => setEditText(e.target.value)}
                      onKeyDown={(e) => {
                        if (e.key === 'Enter' && !e.nativeEvent.isComposing) {
                          e.preventDefault();
                          e.stopPropagation();
                          void commitEdit(item.id);
                        } else if (e.key === 'Escape') {
                          e.preventDefault();
                          e.stopPropagation();
                          cancelEdit();
                        }
                      }}
                      className="h-7 min-w-0 flex-1 rounded-[6px] border border-line bg-control px-2.5 text-[12px] text-fg outline-none focus:border-accent focus:bg-panel"
                    />
                    <button
                      type="button"
                      title="保存 (Enter)"
                      disabled={!editText.trim()}
                      onClick={() => void commitEdit(item.id)}
                      className="lm-press flex h-7 w-7 shrink-0 items-center justify-center rounded-full bg-cta text-cta-fg shadow-lm-cta hover:bg-cta-hover disabled:opacity-40 cursor-pointer"
                    >
                      <Check className="h-3.5 w-3.5" strokeWidth={2} />
                    </button>
                    <button
                      type="button"
                      title="取消 (Esc)"
                      onClick={cancelEdit}
                      className="flex h-7 w-7 shrink-0 items-center justify-center rounded-[6px] text-fg-muted hover:bg-control hover:text-fg cursor-pointer"
                    >
                      <X className="h-3.5 w-3.5" strokeWidth={1.75} />
                    </button>
                  </div>
                </div>
              );
            }

            return (
              <div
                key={item.id}
                className={`group/mem flex items-start justify-between gap-2.5 rounded-[8px] border px-3 py-2.5 transition-colors ${
                  isEnabled
                    ? 'border-line bg-panel hover:border-line-strong'
                    : 'border-line bg-control/50 opacity-70'
                }`}
              >
                <div className="min-w-0 flex-1">
                  <div className="mb-1 flex flex-wrap items-center gap-1.5">
                    <span
                      className={`inline-flex items-center rounded-[5px] px-1.5 py-0.5 text-[11px] leading-none font-medium ${catMeta.badgeClass}`}
                    >
                      {catMeta.label}
                    </span>
                    {!isEnabled && (
                      <span className="inline-flex items-center rounded-[5px] border border-line bg-control px-1.5 py-0.5 text-[11px] leading-none font-medium text-fg-faint">
                        已暂停
                      </span>
                    )}
                  </div>
                  <div
                    role={readOnly ? undefined : 'button'}
                    tabIndex={readOnly ? undefined : 0}
                    title={readOnly ? undefined : '点击编辑记忆内容'}
                    onClick={() => {
                      if (!readOnly) startEdit(item);
                    }}
                    onKeyDown={(e) => {
                      if (!readOnly && (e.key === 'Enter' || e.key === ' ')) {
                        e.preventDefault();
                        startEdit(item);
                      }
                    }}
                    className={`break-words text-[12px] leading-relaxed ${
                      readOnly ? '' : 'cursor-text'
                    } ${
                      isEnabled
                        ? 'text-fg'
                        : 'text-fg-faint line-through decoration-line-strong'
                    }`}
                  >
                    {item.text}
                  </div>
                </div>

                {!readOnly && (
                  <div className="mt-0.5 flex shrink-0 items-center gap-1.5">
                    <button
                      type="button"
                      title="编辑"
                      onPointerDown={(e) => e.stopPropagation()}
                      onClick={(e) => {
                        e.stopPropagation();
                        startEdit(item);
                      }}
                      className="rounded-[6px] p-1 text-fg-muted opacity-70 transition-opacity sm:opacity-0 group-hover/mem:opacity-100 group-focus-within/mem:opacity-100 focus-visible:opacity-100 hover:bg-control hover:text-fg cursor-pointer"
                    >
                      <Pencil className="h-3 w-3" strokeWidth={1.75} />
                    </button>
                    <CompactMemorySwitch
                      checked={isEnabled}
                      onChange={(next) => void handleToggleEnabled(item.id, next)}
                    />
                    <button
                      type="button"
                      title="删除"
                      onPointerDown={(e) => e.stopPropagation()}
                      onClick={(e) => {
                        e.stopPropagation();
                        void handleDelete(item.id);
                      }}
                      className="rounded-[6px] p-1 text-fg-muted opacity-70 transition-opacity sm:opacity-0 group-hover/mem:opacity-100 group-focus-within/mem:opacity-100 focus-visible:opacity-100 hover:bg-danger/12 hover:text-danger cursor-pointer"
                    >
                      <Trash2 className="h-3.5 w-3.5" strokeWidth={1.75} />
                    </button>
                  </div>
                )}
              </div>
            );
          })
        )}
      </div>

      {/* Bottom Quick-Add Bar (hidden when readOnly) */}
      {readOnly ? (
        <div className="mt-2.5 rounded-[8px] border border-line bg-control px-3 py-2 text-[11px] text-fg-muted">
          只读模式（仅「个人全局」可编辑）
        </div>
      ) : (
        <div className="mt-3 flex items-center gap-1.5">
          <div ref={catMenuWrapRef} className="relative shrink-0">
            {catMenuOpen && (
              <div
                style={{ zIndex: LAYERS.SETTINGS + 2 }}
                className="lumen-anim-popover-up-left absolute bottom-full left-0 mb-1.5 w-32 rounded-[8px] border border-line-strong bg-elevated p-1 text-[12px] shadow-lm-md"
              >
                {MEMORY_CATEGORIES.map((cat) => {
                  const selected = newCategory === cat.id;
                  return (
                    <button
                      key={cat.id}
                      type="button"
                      onClick={() => {
                        setNewCategory(cat.id);
                        setCatMenuOpen(false);
                      }}
                      className={`flex w-full items-center justify-between rounded-[6px] px-2.5 py-1.5 text-left text-[12px] transition-colors cursor-pointer ${
                        selected
                          ? 'bg-control font-medium text-fg'
                          : 'text-fg-muted hover:bg-hover hover:text-fg'
                      }`}
                    >
                      <span>{cat.label}</span>
                      {selected && <Check className="h-3 w-3 shrink-0 text-accent" strokeWidth={2} />}
                    </button>
                  );
                })}
              </div>
            )}

            <button
              type="button"
              title="选择记忆分类"
              onClick={() => setCatMenuOpen((v) => !v)}
              className={`inline-flex items-center gap-1 rounded-[8px] border border-line bg-control font-medium text-fg transition-colors hover:border-line-strong hover:bg-hover cursor-pointer ${
                compact ? 'h-8 px-2 text-[12px]' : 'h-9 px-2.5 text-[12px]'
              }`}
            >
              <span>{selectedNewCatMeta.label}</span>
              <ChevronDown
                className={`h-3 w-3 opacity-70 transition-transform ${
                  catMenuOpen ? 'rotate-180' : ''
                }`}
                strokeWidth={1.75}
              />
            </button>
          </div>

          <div className="relative min-w-0 flex-1">
            <input
              value={newText}
              maxLength={160}
              onChange={(e) => setNewText(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === 'Enter' && !e.nativeEvent.isComposing) {
                  e.preventDefault();
                  void handleAdd();
                }
              }}
              placeholder={placeholder}
              className={`w-full rounded-[8px] border border-line bg-control text-fg outline-none transition-colors placeholder:text-fg-faint focus:border-accent focus:bg-panel focus:ring-2 focus:ring-accent-ring ${
                compact ? 'h-8 px-2.5 text-[12px]' : 'h-9 px-3 text-[13px]'
              } ${newText.length >= 120 ? 'pr-12' : ''}`}
            />
            {newText.length >= 120 && (
              <span className="pointer-events-none absolute top-1/2 right-2.5 -translate-y-1/2 font-mono text-[11px] text-fg-faint tabular-nums">
                {newText.length}/160
              </span>
            )}
          </div>

          <button
            type="button"
            disabled={!newText.trim()}
            onClick={() => void handleAdd()}
            className={`lm-press inline-flex shrink-0 items-center justify-center gap-1 rounded-full bg-cta font-medium text-cta-fg shadow-lm-cta transition hover:bg-cta-hover disabled:opacity-40 cursor-pointer disabled:cursor-not-allowed ${
              compact ? 'h-8 px-3 text-[12px]' : 'h-9 px-4 text-[13px]'
            }`}
          >
            <Plus className="h-3.5 w-3.5" strokeWidth={1.75} />
            <span>添加</span>
          </button>
        </div>
      )}
    </div>
  );
}

const EMPTY_MEMORIES: CanvasMemoryItem[] = [];

type MemoryPopoverTab = 'bible' | MemoryScope;

interface BibleDraftFields {
  default_ratio: string;
  visual_style: string;
  color_palette: string;
  lighting: string;
  camera_language: string;
  audio_pacing: string;
  negative_constraints: string;
}

function toBibleDraftFields(bible?: ProductionBibleData | null): BibleDraftFields {
  return {
    default_ratio: (bible?.default_ratio ?? '').trim(),
    visual_style: bible?.visual_style ?? '',
    color_palette: bible?.color_palette ?? '',
    lighting: bible?.lighting ?? '',
    camera_language: bible?.camera_language ?? '',
    audio_pacing: bible?.audio_pacing ?? '',
    negative_constraints: bible?.negative_constraints ?? '',
  };
}

const BIBLE_TEXT_FIELD_META: {
  key: Exclude<keyof BibleDraftFields, 'default_ratio'>;
  label: string;
  placeholder: string;
}[] = [
  {
    key: 'visual_style',
    label: '画面风格基调',
    placeholder: '如：35mm 胶片质感、赛博霓虹写实、手绘水彩动画…',
  },
  {
    key: 'color_palette',
    label: '色彩方案',
    placeholder: '如：青橙冷暖对撞、低饱和莫兰迪色系…',
  },
  {
    key: 'lighting',
    label: '光影氛围',
    placeholder: '如：雨夜潮湿反光与体积雾、柔和伦勃朗侧逆光…',
  },
  {
    key: 'camera_language',
    label: '镜头与运镜语言',
    placeholder: '如：中近景浅景深为主、缓慢推轨与呼吸感手持…',
  },
  {
    key: 'audio_pacing',
    label: '声音与节奏',
    placeholder: '如：克制钢琴氛围配乐、环境雨声垫底、快切卡点…',
  },
  {
    key: 'negative_constraints',
    label: '画面全局禁令',
    placeholder: '如：禁止现代电子屏、禁止过曝高饱和塑料感…',
  },
];

type SaveBibleOutcome = 'saved' | 'cleared' | 'inherited_readonly' | 'failed';

function CanvasBibleToneEditor({
  bible,
  readOnly,
  onSaveBible,
  onOpenStyleLibrary,
}: {
  bible?: ProductionBibleData | null;
  readOnly: boolean;
  onSaveBible: (nextBible: ProductionBibleData | null) => Promise<SaveBibleOutcome>;
  onOpenStyleLibrary: () => void;
}) {
  const [draft, setDraft] = useState<BibleDraftFields>(() => toBibleDraftFields(bible));
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    setDraft(toBibleDraftFields(bible));
  }, [bible]);

  const serverSnap = useMemo(() => toBibleDraftFields(bible), [bible]);
  const isDirty =
    draft.default_ratio.trim() !== serverSnap.default_ratio.trim() ||
    draft.visual_style.trim() !== serverSnap.visual_style.trim() ||
    draft.color_palette.trim() !== serverSnap.color_palette.trim() ||
    draft.lighting.trim() !== serverSnap.lighting.trim() ||
    draft.camera_language.trim() !== serverSnap.camera_language.trim() ||
    draft.audio_pacing.trim() !== serverSnap.audio_pacing.trim() ||
    draft.negative_constraints.trim() !== serverSnap.negative_constraints.trim();

  const hasActive = hasActiveProductionBible(bible);
  const presetTitles = [bible?.preset_style_title, bible?.preset_format_title]
    .map((t) => (typeof t === 'string' ? t.trim() : ''))
    .filter(Boolean);

  const handleSave = async (overrideDraft?: BibleDraftFields) => {
    if (readOnly || saving) return;
    const effectiveDraft = overrideDraft ?? draft;
    setSaving(true);
    try {
      const nextPayload = buildUpdatedProductionBible(effectiveDraft, bible);
      const outcome = await onSaveBible(nextPayload);
      if (outcome === 'saved') {
        useRuntimeStore.getState().showToast('画布基调已保存', 'success');
      } else if (outcome === 'cleared') {
        setDraft(toBibleDraftFields(null));
        useRuntimeStore.getState().showToast('已清空画布基调', 'info');
      } else if (outcome === 'inherited_readonly') {
        useRuntimeStore
          .getState()
          .showToast('已清除本画布覆盖项，当前显示继承自所属项目的基调', 'info');
      }
    } finally {
      setSaving(false);
    }
  };

  const handleClearBible = async () => {
    if (readOnly || saving) return;
    setSaving(true);
    try {
      const outcome = await onSaveBible(null);
      if (outcome === 'cleared') {
        setDraft(toBibleDraftFields(null));
        useRuntimeStore.getState().showToast('已清空画布基调', 'info');
      } else if (outcome === 'inherited_readonly') {
        useRuntimeStore
          .getState()
          .showToast('已清除本画布覆盖项，当前显示继承自所属项目的基调', 'info');
      }
    } finally {
      setSaving(false);
    }
  };

  const ratioChoices: readonly string[] = PRODUCTION_BIBLE_RATIO_OPTIONS;
  const customActiveRatio =
    draft.default_ratio && !ratioChoices.includes(draft.default_ratio)
      ? draft.default_ratio
      : null;

  return (
    <div className="space-y-3">
      <div className="flex items-center justify-between gap-2 rounded-[8px] border border-line bg-control/55 px-2.5 py-2">
        <div className="min-w-0 flex-1">
          <div className="text-[11px] font-medium text-fg">
            {presetTitles.length > 0
              ? `当前预设：${presetTitles.join(' + ')}`
              : '全画布统一视觉、画幅与声音基调'}
          </div>
          <div className="mt-0.5 text-[11px] text-fg-faint">
            Agent 规划分镜与出片时将自动遵循以下画布基调
          </div>
        </div>
        <button
          type="button"
          onClick={onOpenStyleLibrary}
          className="inline-flex shrink-0 items-center gap-1 rounded-[6px] border border-line bg-panel px-2 py-1 text-[11px] font-medium text-accent transition-colors hover:border-accent/40 hover:bg-accent-soft cursor-pointer"
        >
          <Palette className="h-3 w-3" strokeWidth={1.75} />
          <span>从风格库选</span>
        </button>
      </div>

      {/* 默认画幅 */}
      <div>
        <div className="mb-1.5 flex items-center justify-between">
          <span className="text-[11px] font-medium text-fg-muted">默认画幅</span>
          {draft.default_ratio && (
            <span className="font-mono text-[11px] text-accent">{draft.default_ratio}</span>
          )}
        </div>
        <div className="flex flex-wrap gap-1">
          <button
            type="button"
            disabled={readOnly || saving}
            onClick={() => {
              const nextDraft = { ...draft, default_ratio: '' };
              setDraft(nextDraft);
            }}
            className={`rounded-[6px] border px-2 py-1 text-[11px] font-medium transition-colors cursor-pointer disabled:pointer-events-none disabled:opacity-50 ${
              !draft.default_ratio
                ? 'border-accent/45 bg-accent-soft text-accent'
                : 'border-line bg-control text-fg-muted hover:border-line-strong hover:text-fg'
            }`}
          >
            不锁定
          </button>
          {ratioChoices.map((ratio) => {
            const active = draft.default_ratio === ratio;
            return (
              <button
                key={ratio}
                type="button"
                disabled={readOnly || saving}
                onClick={() => {
                  const nextDraft = { ...draft, default_ratio: ratio };
                  setDraft(nextDraft);
                }}
                className={`rounded-[6px] border px-2 py-1 font-mono text-[11px] font-medium transition-colors cursor-pointer disabled:pointer-events-none disabled:opacity-50 ${
                  active
                    ? 'border-accent/45 bg-accent-soft text-accent'
                    : 'border-line bg-control text-fg-muted hover:border-line-strong hover:text-fg'
                }`}
              >
                {ratio}
              </button>
            );
          })}
          {customActiveRatio && (
            <span className="rounded-[6px] border border-accent/45 bg-accent-soft px-2 py-1 font-mono text-[11px] font-medium text-accent">
              {customActiveRatio}
            </span>
          )}
        </div>
      </div>

      {/* Structured Tone Text Fields */}
      <div className="max-h-[272px] space-y-2.5 overflow-y-auto pr-1">
        {BIBLE_TEXT_FIELD_META.map((field) => (
          <div key={field.key}>
            <label className="mb-1 block text-[11px] font-medium text-fg-muted">
              {field.label}
            </label>
            <textarea
              rows={2}
              disabled={readOnly || saving}
              value={draft[field.key]}
              placeholder={field.placeholder}
              onChange={(e) =>
                setDraft((prev) => ({
                  ...prev,
                  [field.key]: e.target.value,
                }))
              }
              onKeyDown={(e) => {
                if ((e.metaKey || e.ctrlKey) && e.key === 'Enter' && !e.nativeEvent.isComposing) {
                  e.preventDefault();
                  void handleSave();
                }
              }}
              className="w-full resize-y rounded-[8px] border border-line bg-control/75 px-2.5 py-1.5 text-[12px] leading-relaxed text-fg outline-none transition-colors placeholder:text-fg-faint focus:border-accent focus:bg-panel focus:ring-2 focus:ring-accent-ring disabled:opacity-55"
            />
          </div>
        ))}
      </div>

      {/* Footer Actions */}
      {readOnly ? (
        <div className="rounded-[8px] border border-line bg-control px-3 py-2 text-[11px] text-fg-muted">
          当前画布为只读模式，无法修改画布基调
        </div>
      ) : (
        <div className="flex items-center justify-between gap-2 border-t border-line pt-2.5">
          <button
            type="button"
            disabled={saving || (!hasActive && !isDirty)}
            onClick={() => void handleClearBible()}
            className="inline-flex h-8 items-center gap-1 rounded-[8px] px-2.5 text-[12px] font-medium text-fg-muted transition-colors hover:bg-danger/12 hover:text-danger disabled:pointer-events-none disabled:opacity-40 cursor-pointer"
          >
            <Trash2 className="h-3.5 w-3.5" strokeWidth={1.75} />
            <span>清空画布基调</span>
          </button>

          <div className="flex items-center gap-1.5">
            {isDirty && (
              <button
                type="button"
                disabled={saving}
                onClick={() => setDraft(toBibleDraftFields(bible))}
                title="还原未保存修改"
                className="inline-flex h-8 items-center gap-1 rounded-[8px] px-2 text-[12px] text-fg-muted transition-colors hover:bg-control hover:text-fg cursor-pointer"
              >
                <RotateCcw className="h-3 w-3" strokeWidth={1.75} />
                <span>还原</span>
              </button>
            )}
            <button
              type="button"
              disabled={saving || !isDirty}
              onClick={() => void handleSave()}
              className="lm-press inline-flex h-8 items-center justify-center gap-1 rounded-full bg-cta px-3.5 text-[12px] font-medium text-cta-fg shadow-lm-cta transition hover:bg-cta-hover disabled:cursor-not-allowed disabled:opacity-40 cursor-pointer"
            >
              <Check className="h-3.5 w-3.5" strokeWidth={2} />
              <span>{saving ? '保存中…' : '保存基调'}</span>
            </button>
          </div>
        </div>
      )}
    </div>
  );
}

export const CanvasMemoryPopover = memo(function CanvasMemoryPopover({
  readOnly,
}: { readOnly?: boolean } = {}) {
  const [open, setOpen] = useState(false);
  const [activeTab, setActiveTab] = useState<MemoryPopoverTab>('canvas');
  const [popoverPos, setPopoverPos] = useState<{ top: number; left: number }>({
    top: 52,
    left: 16,
  });

  const triggerRef = useRef<HTMLButtonElement | null>(null);
  const popoverRef = useRef<HTMLDivElement | null>(null);

  useEscapeLayer(open, () => setOpen(false), LAYERS.SETTINGS);

  const receptionOpen = useCanvasStore((s) => s.receptionOpen);
  const canEditActiveCanvas = useCanvasStore((s) => s.canEditActiveCanvas);
  const activeFolderCanEdit = useCanvasStore((s) => s.activeFolderCanEdit);
  const effectiveCanvasReadOnly = Boolean(readOnly) || !canEditActiveCanvas;
  const effectiveProjectReadOnly =
    Boolean(readOnly) || !canEditActiveCanvas || !activeFolderCanEdit;
  const canvasMemories = useCanvasStore((s) => s.canvasSettings.memories ?? EMPTY_MEMORIES);
  const productionBible = useCanvasStore((s) => s.canvasSettings.production_bible);
  const updateCanvasSettings = useCanvasStore((s) => s.updateCanvasSettings);
  const updateCanvasMemories = useCanvasStore((s) => s.updateCanvasMemories);
  const activeFolderId = useCanvasStore((s) => s.activeFolderId);
  const activeFolderName = useCanvasStore((s) => s.activeFolderName);
  const folderMemoriesById = useCanvasStore((s) => s.folderMemoriesById);
  const loadFolderMemories = useCanvasStore((s) => s.loadFolderMemories);
  const updateActiveFolderMemories = useCanvasStore((s) => s.updateActiveFolderMemories);

  const settingsModalOpen = useRuntimeStore((s) => s.settingsModalOpen);
  const sidebarCollapsed = useRuntimeStore((s) => s.sidebarCollapsed);
  const sidebarWidth = useRuntimeStore((s) => (open ? s.sidebarWidth : 0));
  const receptionWidth = useRuntimeStore((s) => (open ? s.receptionWidth : 0));
  const openSettingsModal = useRuntimeStore((s) => s.openSettingsModal);
  const openLibraryDrawer = useRuntimeStore((s) => s.openLibraryDrawer);

  const folderMemories = useMemo(
    () => (activeFolderId ? (folderMemoriesById[activeFolderId] ?? EMPTY_MEMORIES) : EMPTY_MEMORIES),
    [activeFolderId, folderMemoriesById],
  );

  const { userMemories, updateUserMemories } = useUserMemoriesUpdater();

  const bibleActive = useMemo(() => hasActiveProductionBible(productionBible), [productionBible]);
  const bibleFieldCount = useMemo(
    () => countActiveProductionBibleFields(productionBible),
    [productionBible],
  );
  const canvasActiveCount = useMemo(
    () => canvasMemories.filter((m) => m.enabled !== false).length,
    [canvasMemories],
  );
  const projectActiveCount = useMemo(
    () =>
      activeFolderId
        ? folderMemories.filter((m) => m.enabled !== false).length
        : 0,
    [activeFolderId, folderMemories],
  );
  const userActiveCount = useMemo(
    () => userMemories.filter((m) => m.enabled !== false).length,
    [userMemories],
  );
  const copy = useCopy();
  const totalActiveCount =
    canvasActiveCount + projectActiveCount + userActiveCount + (bibleActive ? 1 : 0);

  const updateAnchorPosition = useCallback(() => {
    const btn = triggerRef.current;
    if (!btn) return;
    const rect = btn.getBoundingClientRect();
    const popWidth = Math.min(424, window.innerWidth - 24);
    const maxLeft = Math.max(12, window.innerWidth - popWidth - 12);
    const left = Math.min(Math.max(12, rect.right - popWidth), maxLeft);
    const top = Math.max(12, Math.min(window.innerHeight - 80, rect.bottom + 6));
    setPopoverPos({ top, left });
  }, []);

  useEffect(() => {
    if (!receptionOpen || settingsModalOpen) {
      setOpen(false);
    }
  }, [receptionOpen, settingsModalOpen]);

  useLayoutEffect(() => {
    if (!open) return;
    updateAnchorPosition();
    const t1 = window.setTimeout(updateAnchorPosition, 180);
    const t2 = window.setTimeout(updateAnchorPosition, 350);
    return () => {
      window.clearTimeout(t1);
      window.clearTimeout(t2);
    };
  }, [open, sidebarCollapsed, sidebarWidth, receptionWidth, updateAnchorPosition]);

  useEffect(() => {
    if (!open || !activeFolderId) return;
    void loadFolderMemories(activeFolderId).catch(() => {});
  }, [open, activeFolderId, loadFolderMemories]);

  useEffect(() => {
    if (!open) return;
    const onPointerDown = (e: PointerEvent) => {
      const tgt = e.target as Node | null;
      if (!tgt) return;
      if (triggerRef.current?.contains(tgt)) return;
      if (popoverRef.current?.contains(tgt)) return;
      setOpen(false);
    };
    const onResize = () => updateAnchorPosition();

    window.addEventListener('pointerdown', onPointerDown, true);
    window.addEventListener('resize', onResize);
    return () => {
      window.removeEventListener('pointerdown', onPointerDown, true);
      window.removeEventListener('resize', onResize);
    };
  }, [open, updateAnchorPosition]);

  const triggerToneClass = open
    ? 'bg-control text-fg'
    : totalActiveCount > 0
      ? 'bg-accent-soft text-accent hover:opacity-90'
      : 'text-fg-muted hover:bg-control hover:text-fg';

  const scopeTabs: { id: MemoryPopoverTab; label: string; count?: number; dot?: boolean }[] = [
    {
      id: 'bible',
      label: '画布基调',
      count: bibleFieldCount > 0 ? bibleFieldCount : undefined,
      dot: bibleActive,
    },
    { id: 'canvas', label: '本画布', count: canvasMemories.length },
    {
      id: 'project',
      label: '所属项目',
      count: activeFolderId ? folderMemories.length : undefined,
    },
    { id: 'user', label: '个人全局', count: userMemories.length },
  ];

  const handleSaveProductionBible = useCallback(
    async (nextBible: ProductionBibleData | null): Promise<SaveBibleOutcome> => {
      const ok = await updateCanvasSettings({ production_bible: nextBible });
      if (!ok) return 'failed';
      if (nextBible !== null) return 'saved';
      const stillInherited = hasActiveProductionBible(
        useCanvasStore.getState().canvasSettings?.production_bible,
      );
      if (!stillInherited) return 'cleared';
      if (activeFolderId && !effectiveProjectReadOnly) {
        try {
          await updateFolderSettingsApi(activeFolderId, { production_bible: null });
          await updateCanvasSettings({ production_bible: null });
          return hasActiveProductionBible(
            useCanvasStore.getState().canvasSettings?.production_bible,
          )
            ? 'inherited_readonly'
            : 'cleared';
        } catch {
          return 'inherited_readonly';
        }
      }
      return 'inherited_readonly';
    },
    [activeFolderId, effectiveProjectReadOnly, updateCanvasSettings],
  );

  return (
    <>
      <button
        ref={triggerRef}
        type="button"
        aria-haspopup="dialog"
        aria-expanded={open}
        aria-label={copy('画布基调与记忆','畫布基調與記憶','Canvas direction and memory') + (totalActiveCount ? ' · ' + totalActiveCount : '')}
        title={
          totalActiveCount > 0
            ? `画布基调与记忆（已启用 ${totalActiveCount} 项${bibleActive ? ' · 含画布基调' : ''}）`
            : '画布基调与记忆'
        }
        onClick={() => {
          setOpen((prev) => {
            if (!prev) {
              setActiveTab(hasActiveProductionBible(productionBible) ? 'bible' : 'canvas');
            }
            return !prev;
          });
        }}
        className={`relative inline-flex h-7 shrink-0 items-center justify-center gap-1 rounded-[8px] text-[11px] font-medium tabular-nums transition-colors cursor-pointer ${
          totalActiveCount > 0 ? 'px-2' : 'w-7 px-0'
        } ${triggerToneClass}`}
      >
        <Brain className="h-4 w-4 shrink-0" strokeWidth={1.75} />
        {totalActiveCount > 0 && <span className="font-mono">{totalActiveCount}</span>}
        {bibleActive && (
          <span
            aria-hidden="true"
            className="h-1.5 w-1.5 shrink-0 rounded-full bg-accent"
          />
        )}
      </button>

      {open &&
        typeof document !== 'undefined' &&
        createPortal(
          <div
            ref={popoverRef}
            data-lumen-memory-popover="true"
            role="dialog"
            aria-label="画布基调与记忆设定"
            onKeyDown={(e) => {
              if (e.key !== 'Escape') e.stopPropagation();
            }}
            style={{ top: popoverPos.top, left: popoverPos.left, zIndex: LAYERS.SETTINGS }}
            className="lumen-anim-popover-tr fixed max-h-[calc(100vh-64px)] w-[424px] max-w-[calc(100vw-24px)] overflow-y-auto rounded-[12px] border border-line-strong bg-elevated p-[18px] text-[12px] text-fg shadow-lm-lg"
          >
            {/* Header */}
            <div className="flex items-center justify-between gap-2">
              <div className="flex items-center gap-1.5">
                <Brain className="h-4 w-4 text-accent" strokeWidth={1.75} />
                <span className="text-[13px] font-semibold text-fg">画布基调与记忆</span>
                <HelpTip
                  label="生效优先级：当轮指令 > 画布基调 / 本画布 > 所属项目 > 个人全局"
                  ariaLabel="生效优先级说明"
                />
              </div>
              <button
                type="button"
                onClick={() => {
                  setOpen(false);
                  openSettingsModal(
                    true,
                    'memory',
                    activeTab === 'bible' ? 'canvas' : activeTab,
                  );
                }}
                className="inline-flex items-center gap-1 rounded-[6px] px-2 py-1 text-[12px] font-medium text-fg-muted transition-colors hover:bg-control hover:text-fg cursor-pointer"
              >
                <span>全部设置</span>
                <ArrowRight className="h-3 w-3" strokeWidth={1.75} />
              </button>
            </div>

            {/* Segmented Scope Tabs */}
            <div className="mt-3 mb-2.5 grid grid-cols-4 gap-0.5 rounded-[8px] border border-line bg-control p-0.5">
              {scopeTabs.map((tab) => {
                const active = activeTab === tab.id;
                return (
                  <button
                    key={tab.id}
                    type="button"
                    onClick={() => setActiveTab(tab.id)}
                    className={`inline-flex h-7 items-center justify-center gap-1 rounded-[6px] px-1.5 text-[12px] font-medium transition-colors cursor-pointer ${
                      active
                        ? 'bg-panel text-fg shadow-lm-sm'
                        : 'text-fg-muted hover:text-fg'
                    }`}
                  >
                    {tab.dot && (
                      <span
                        aria-hidden="true"
                        className="h-1.5 w-1.5 shrink-0 rounded-full bg-accent"
                      />
                    )}
                    <span className="truncate">{tab.label}</span>
                    {tab.count !== undefined && (
                      <span className="font-mono text-[11px] opacity-75 tabular-nums">
                        ({tab.count})
                      </span>
                    )}
                  </button>
                );
              })}
            </div>

            {/* Scope Content */}
            {activeTab === 'bible' && (
              <CanvasBibleToneEditor
                bible={productionBible}
                readOnly={effectiveCanvasReadOnly}
                onSaveBible={handleSaveProductionBible}
                onOpenStyleLibrary={() => {
                  setOpen(false);
                  openLibraryDrawer(true, 'styles');
                }}
              />
            )}

            {activeTab === 'canvas' && (
              <div>
                <MemoryTierListEditor
                  compact
                  readOnly={effectiveCanvasReadOnly}
                  memories={canvasMemories}
                  onChange={updateCanvasMemories}
                  placeholder="新增本画布设定（如：主角穿深蓝风衣）..."
                  emptyTitle="暂无本画布记忆"
                />
              </div>
            )}

            {activeTab === 'project' && (
              <div>
                {activeFolderId ? (
                  <>
                    <div className="mb-2 flex items-center gap-1.5 text-[11px] text-fg-muted">
                      <FolderOpen className="h-3.5 w-3.5 shrink-0 text-accent" strokeWidth={1.75} />
                      <span className="truncate">{activeFolderName || '未命名项目'}</span>
                    </div>
                    <MemoryTierListEditor
                      compact
                      readOnly={effectiveProjectReadOnly}
                      memories={folderMemories}
                      onChange={(nextOrUpdater) =>
                        updateActiveFolderMemories(activeFolderId, nextOrUpdater)
                      }
                      placeholder="新增项目共享设定（如：固定角色与品牌色）..."
                      emptyTitle="暂无项目共享记忆"
                    />
                  </>
                ) : (
                  <div className="flex flex-col items-center justify-center rounded-[8px] border border-dashed border-line-strong px-4 py-8 text-center">
                    <FolderOpen className="h-6 w-6 text-fg-faint" strokeWidth={1.75} />
                    <div className="mt-2 text-[12px] font-medium text-fg">
                      归入项目文件夹后可多画布共享记忆
                    </div>
                  </div>
                )}
              </div>
            )}

            {activeTab === 'user' && (
              <div>
                <MemoryTierListEditor
                  compact
                  memories={userMemories}
                  onChange={updateUserMemories}
                  placeholder="新增个人全局记忆（如：产品图默认 4:5）..."
                  emptyTitle="暂无个人长期记忆"
                />
              </div>
            )}
          </div>,
          document.body,
        )}
    </>
  );
});
