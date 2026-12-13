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
  Pencil,
  Plus,
  Trash2,
  X,
} from 'lucide-react';
import { useEscapeLayer } from '@/hooks/useEscapeLayer';
import { fetchFolderDetailApi, updateUserPreferencesApi } from '@/lib/api';
import { LAYERS } from '@/lib/layers';
import { useAuthStore } from '@/store/useAuthStore';
import { type MemoryListUpdater, useCanvasStore } from '@/store/useCanvasStore';
import {
  type MemorySavedBannerState,
  useRuntimeStore,
} from '@/store/useRuntimeStore';
import type {
  CanvasMemoryItem,
  MemoryCategory,
  MemoryScope,
} from '@/types/canvas';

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

let userMemSeq = 0;
let userMemInFlight = 0;
let userMemBaseline: CanvasMemoryItem[] = [];
let userMemBaselineSeq = 0;

export function bumpUserMemSeq(latestMems?: CanvasMemoryItem[]): void {
  const seq = ++userMemSeq;
  if (latestMems) {
    userMemBaseline = latestMems;
    userMemBaselineSeq = seq;
  }
}

export async function applyUserMemoriesUpdate(
  nextOrUpdater: MemoryListUpdater,
  errorFallbackMsg = '保存个人记忆失败',
): Promise<void> {
  const auth = useAuthStore.getState();
  const curUser = auth.user;
  const curToken = auth.token;
  if (!curUser || !curToken) return;

  const prevMems = curUser.preferences?.memories ?? [];
  const next =
    typeof nextOrUpdater === 'function' ? nextOrUpdater(prevMems) : nextOrUpdater;

  const seq = ++userMemSeq;
  if (userMemInFlight === 0) {
    userMemBaseline = prevMems;
    userMemBaselineSeq = 0;
  }
  userMemInFlight += 1;

  auth.setSession(curToken, {
    ...curUser,
    preferences: {
      ...curUser.preferences,
      memories: next,
    },
  });

  try {
    const updated = await updateUserPreferencesApi({ memories: next });
    if (useAuthStore.getState().token !== curToken) return;
    const serverMems = updated.preferences?.memories ?? next;
    if (seq > userMemBaselineSeq) {
      userMemBaseline = serverMems;
      userMemBaselineSeq = seq;
    }
    if (seq !== userMemSeq) return;
    useAuthStore.getState().setSession(curToken, updated);
  } catch (err) {
    if (useAuthStore.getState().token !== curToken) return;
    if (seq === userMemSeq) {
      const latestUser = useAuthStore.getState().user;
      if (latestUser) {
        useAuthStore.getState().setSession(curToken, {
          ...latestUser,
          preferences: {
            ...latestUser.preferences,
            memories: userMemBaseline,
          },
        });
      }
    }
    useRuntimeStore
      .getState()
      .showToast(err instanceof Error ? err.message : errorFallbackMsg, 'warning');
  } finally {
    userMemInFlight = Math.max(0, userMemInFlight - 1);
  }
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
  emptyHint = '手动添加，或在对话中直接对 Agent 说「记住…」',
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
                      onClick={() => startEdit(item)}
                      className="rounded-[6px] p-1 text-fg-muted opacity-0 transition-opacity group-hover/mem:opacity-100 group-focus-within/mem:opacity-100 focus-visible:opacity-100 hover:bg-control hover:text-fg cursor-pointer"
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
                      onClick={() => void handleDelete(item.id)}
                      className="rounded-[6px] p-1 text-fg-muted opacity-0 transition-opacity group-hover/mem:opacity-100 group-focus-within/mem:opacity-100 focus-visible:opacity-100 hover:bg-danger/12 hover:text-danger cursor-pointer"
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
          当前为只读浏览模式，仅可查看记忆设定；「个人全局」记忆仍可自由编辑。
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

export const CanvasMemoryPopover = memo(function CanvasMemoryPopover({
  readOnly,
}: { readOnly?: boolean } = {}) {
  const [open, setOpen] = useState(false);
  const [activeScope, setActiveScope] = useState<MemoryScope>('canvas');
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

  const folderMemories = useMemo(
    () => (activeFolderId ? (folderMemoriesById[activeFolderId] ?? EMPTY_MEMORIES) : EMPTY_MEMORIES),
    [activeFolderId, folderMemoriesById],
  );

  const { userMemories, updateUserMemories } = useUserMemoriesUpdater();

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
  const totalActiveCount = canvasActiveCount + projectActiveCount + userActiveCount;

  const updateAnchorPosition = useCallback(() => {
    const btn = triggerRef.current;
    if (!btn) return;
    const rect = btn.getBoundingClientRect();
    const popWidth = Math.min(384, window.innerWidth - 24);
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

  const scopeTabs: { id: MemoryScope; label: string; count?: number }[] = [
    { id: 'canvas', label: '本画布', count: canvasMemories.length },
    {
      id: 'project',
      label: '所属项目',
      count: activeFolderId ? folderMemories.length : undefined,
    },
    { id: 'user', label: '个人全局', count: userMemories.length },
  ];

  return (
    <>
      <button
        ref={triggerRef}
        type="button"
        aria-haspopup="dialog"
        aria-expanded={open}
        title={totalActiveCount > 0 ? `画布与个人记忆（已启用 ${totalActiveCount} 条）` : '画布与个人记忆'}
        onClick={() => {
          setOpen((prev) => {
            if (!prev) setActiveScope('canvas');
            return !prev;
          });
        }}
        className={`inline-flex h-7 shrink-0 items-center justify-center gap-1 rounded-[8px] text-[11px] font-medium tabular-nums transition-colors cursor-pointer ${
          totalActiveCount > 0 ? 'px-2' : 'w-7 px-0'
        } ${triggerToneClass}`}
      >
        <Brain className="h-4 w-4 shrink-0" strokeWidth={1.75} />
        {totalActiveCount > 0 && <span className="font-mono">{totalActiveCount}</span>}
      </button>

      {open &&
        typeof document !== 'undefined' &&
        createPortal(
          <div
            ref={popoverRef}
            data-lumen-memory-popover="true"
            role="dialog"
            aria-label="记忆与设定"
            onKeyDown={(e) => {
              if (e.key !== 'Escape') e.stopPropagation();
            }}
            style={{ top: popoverPos.top, left: popoverPos.left, zIndex: LAYERS.SETTINGS }}
            className="lumen-anim-popover-tr fixed max-h-[calc(100vh-64px)] w-[396px] max-w-[calc(100vw-24px)] overflow-y-auto rounded-[12px] border border-line-strong bg-elevated p-[18px] text-[12px] text-fg shadow-lm-lg"
          >
            {/* Header */}
            <div className="flex items-center justify-between gap-2">
              <div className="flex items-center gap-1.5">
                <Brain className="h-4 w-4 text-accent" strokeWidth={1.75} />
                <span className="text-[13px] font-semibold text-fg">记忆与设定</span>
              </div>
              <button
                type="button"
                onClick={() => {
                  setOpen(false);
                  openSettingsModal(true, 'memory', activeScope);
                }}
                className="inline-flex items-center gap-1 rounded-[6px] px-2 py-1 text-[12px] font-medium text-fg-muted transition-colors hover:bg-control hover:text-fg cursor-pointer"
              >
                <span>全部设置</span>
                <ArrowRight className="h-3 w-3" strokeWidth={1.75} />
              </button>
            </div>
            <p className="mt-0.5 text-[11px] text-fg-faint">
              优先级：当轮指令 &gt; 本画布 &gt; 所属项目 &gt; 个人全局
            </p>

            {/* Segmented Scope Tabs */}
            <div className="mt-3 mb-2.5 grid grid-cols-3 gap-0.5 rounded-[8px] border border-line bg-control p-0.5">
              {scopeTabs.map((tab) => {
                const active = activeScope === tab.id;
                return (
                  <button
                    key={tab.id}
                    type="button"
                    onClick={() => setActiveScope(tab.id)}
                    className={`inline-flex h-7 items-center justify-center gap-1 rounded-[6px] px-2 text-[12px] font-medium transition-colors cursor-pointer ${
                      active
                        ? 'bg-panel text-fg shadow-lm-sm'
                        : 'text-fg-muted hover:text-fg'
                    }`}
                  >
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
            {activeScope === 'canvas' && (
              <div>
                <div className="mb-2 text-[11px] text-fg-faint">
                  仅在当前画布生效，适合分镜细节、镜头规格与单次设定。
                </div>
                <MemoryTierListEditor
                  compact
                  readOnly={effectiveCanvasReadOnly}
                  memories={canvasMemories}
                  onChange={updateCanvasMemories}
                  placeholder="新增本画布设定（如：主角穿深蓝风衣）..."
                  emptyTitle="暂无本画布记忆"
                  emptyHint={
                    effectiveCanvasReadOnly
                      ? '作者尚未在本画布添加记忆设定'
                      : '可手动添加，或在对话中说「这集记住…」'
                  }
                />
              </div>
            )}

            {activeScope === 'project' && (
              <div>
                {activeFolderId ? (
                  <>
                    <div className="mb-2 flex items-center gap-1.5 text-[11px] text-fg-muted">
                      <FolderOpen className="h-3.5 w-3.5 shrink-0 text-accent" strokeWidth={1.75} />
                      <span className="truncate">
                        项目「{activeFolderName || '未命名项目'}」内所有画布共享
                      </span>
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
                      emptyHint={
                        effectiveProjectReadOnly
                          ? '该项目暂无共享记忆设定'
                          : '添加后该项目内所有分集与画布自动遵循'
                      }
                    />
                  </>
                ) : (
                  <div className="flex flex-col items-center justify-center rounded-[8px] border border-dashed border-line-strong px-4 py-8 text-center">
                    <FolderOpen className="h-6 w-6 text-fg-faint" strokeWidth={1.75} />
                    <div className="mt-2 text-[12px] font-medium text-fg">
                      归入项目文件夹后可多画布共享记忆
                    </div>
                    <p className="mt-1 max-w-[260px] text-[11px] leading-relaxed text-fg-faint">
                      在工作空间将多个分集或系列画布归入同一项目文件夹，即可共享角色形象、视觉基调与固定约束。
                    </p>
                  </div>
                )}
              </div>
            )}

            {activeScope === 'user' && (
              <div>
                <div className="mb-2 text-[11px] text-fg-faint">
                  跨所有项目与画布长期生效的个人审美偏好与协作习惯。
                </div>
                <MemoryTierListEditor
                  compact
                  memories={userMemories}
                  onChange={updateUserMemories}
                  placeholder="新增个人全局记忆（如：产品图默认 4:5）..."
                  emptyTitle="暂无个人长期记忆"
                  emptyHint="对 Agent 说「以后都默认…」即可长期记住"
                />
              </div>
            )}
          </div>,
          document.body,
        )}
    </>
  );
});
