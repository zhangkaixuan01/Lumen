import { useId, useEffect, useMemo, useState } from 'react';
import { ArrowRight, Brain, FolderOpen, Layers, Loader2 } from 'lucide-react';
import { MemoryTierListEditor, useUserMemoriesUpdater } from '@/components/chat/CanvasMemoryPopover';
import {
  Badge,
  Button,
  EmptyState,
  HelpTip,
  SegmentedControl,
  type SegmentedOption,
} from '@/components/ui';
import { useCanvasStore } from '@/store/useCanvasStore';
import { useNavigationStore } from '@/store/useNavigationStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import type { CanvasMemoryItem, MemoryScope } from '@/types/canvas';
import { PANEL_CLS } from './SettingsFields';

const EMPTY_MEMORIES: CanvasMemoryItem[] = [];

/* ==========================================================================
   Section 3: 记忆 (Immediate Persistence — No Footer)
   ========================================================================== */
export function MemorySection() {
  const activeCanvasId = useCanvasStore((s) => s.activeCanvasId);
  const currentView = useCanvasStore((s) => s.currentView);
  const canvases = useCanvasStore((s) => s.canvases);
  const activeFolderId = useCanvasStore((s) => s.activeFolderId);
  const activeFolderName = useCanvasStore((s) => s.activeFolderName);
  const workspaceFolder = useCanvasStore((s) => s.workspaceFolder);
  const folderMemoriesById = useCanvasStore((s) => s.folderMemoriesById);
  const loadFolderMemories = useCanvasStore((s) => s.loadFolderMemories);
  const updateActiveFolderMemories = useCanvasStore((s) => s.updateActiveFolderMemories);
  const canvasMemories = useCanvasStore((s) => s.canvasSettings.memories) ?? EMPTY_MEMORIES;
  const updateCanvasMemories = useCanvasStore((s) => s.updateCanvasMemories);
  const canEditActiveCanvas = useCanvasStore((s) => s.canEditActiveCanvas);
  const activeFolderCanEdit = useCanvasStore((s) => s.activeFolderCanEdit);
  const workspaceFolderCanEdit = useNavigationStore((s) => s.workspaceFolderCanEdit);

  const initialScope = useRuntimeStore((s) => s.settingsMemoryScope);
  const openSettingsModal = useRuntimeStore((s) => s.openSettingsModal);
  const showToast = useRuntimeStore((s) => s.showToast);

  const { user, userMemories, updateUserMemories } = useUserMemoriesUpdater();

  const inCanvas = Boolean(activeCanvasId && currentView === 'canvas');
  const targetFolderId = inCanvas
    ? activeFolderId
    : currentView === 'workspace'
      ? (workspaceFolder?.id ?? null)
      : null;
  const targetFolderName = inCanvas
    ? activeFolderName || '未命名项目'
    : currentView === 'workspace'
      ? workspaceFolder?.name || '未命名项目'
      : '未命名项目';
  const folderMemories = targetFolderId ? (folderMemoriesById[targetFolderId] ?? []) : [];

  const activeCanvasTitle = useMemo(() => {
    if (!inCanvas) return '';
    return canvases.find((c) => c.id === activeCanvasId)?.title || '未命名画布';
  }, [inCanvas, canvases, activeCanvasId]);

  const panelId = useId();
  const [activeTab, setActiveTab] = useState<MemoryScope>(
    () => initialScope ?? (inCanvas ? 'canvas' : targetFolderId ? 'project' : 'user'),
  );
  const [loadingFolder, setLoadingFolder] = useState(false);

  useEffect(() => {
    if (initialScope) {
      setActiveTab(initialScope);
    }
  }, [initialScope]);

  useEffect(() => {
    if (!targetFolderId) return;
    let cancelled = false;
    setLoadingFolder(true);
    loadFolderMemories(targetFolderId)
      .catch((err) => {
        if (!cancelled) {
          showToast(err instanceof Error ? err.message : '加载项目记忆失败', 'warning');
        }
      })
      .finally(() => {
        if (!cancelled) setLoadingFolder(false);
      });
    return () => {
      cancelled = true;
    };
  }, [targetFolderId, loadFolderMemories, showToast]);

  const scopeOptions = useMemo<SegmentedOption<MemoryScope>[]>(() => {
    const items: { id: MemoryScope; title: string; count?: number }[] = [
      { id: 'user', title: '个人长期记忆', count: userMemories.length },
      {
        id: 'project',
        title: '项目记忆',
        count: targetFolderId ? folderMemories.length : undefined,
      },
      {
        id: 'canvas',
        title: '当前画布记忆',
        count: inCanvas ? canvasMemories.length : undefined,
      },
    ];
    return items.map((item) => ({
      value: item.id,
      label: (
        <span className="inline-flex items-center gap-1.5">
          <span>{item.title}</span>
          {item.count !== undefined && (
            <span className="font-mono text-[11px] text-fg-faint tabular-nums">
              {item.count}
            </span>
          )}
        </span>
      ),
    }));
  }, [userMemories.length, targetFolderId, folderMemories.length, inCanvas, canvasMemories.length]);

  const customInstructions = (user?.preferences?.custom_instructions ?? '').trim();
  const folderReadOnly = inCanvas
    ? !canEditActiveCanvas || !activeFolderCanEdit
    : !workspaceFolderCanEdit;

  return (
    <div className="space-y-4">
      {/* Scope Switcher + Compact Precedence Tooltip */}
      <div className="flex items-center gap-2.5">
        <SegmentedControl
          panelId={panelId}
          ariaLabel="记忆范围"
          fullWidth
          value={activeTab}
          onChange={setActiveTab}
          options={scopeOptions}
          className="min-w-0 flex-1"
        />
        <HelpTip label="优先级：当轮指令 > 当前画布 > 项目 > 个人长期记忆" />
      </div>

      {/* Scope 1: 个人长期记忆 */}
      {activeTab === 'user' && (
        <div id={panelId} role="tabpanel" aria-labelledby={panelId + '-' + activeTab} className={PANEL_CLS}>
          <div className="mb-4 flex flex-wrap items-center justify-between gap-3 rounded-[8px] border border-line bg-control/60 px-3.5 py-2.5 text-[12px]">
            <div className="min-w-0 flex-1">
              <div className="font-medium text-fg">全局创作指令</div>
              <div className="mt-0.5 truncate text-fg-faint">
                {customInstructions || '未设置'}
              </div>
            </div>
            <Button
              variant="secondary"
              size="sm"
              onClick={() => openSettingsModal(true, 'preferences')}
            >
              <span>编辑指令</span>
              <ArrowRight className="h-3.5 w-3.5" />
            </Button>
          </div>

          <MemoryTierListEditor
            memories={userMemories}
            onChange={updateUserMemories}
            placeholder="例如，产品图默认 4:5"
            emptyTitle="暂无个人长期记忆"
          />
        </div>
      )}

      {/* Scope 2: 项目记忆 */}
      {activeTab === 'project' && (
        <div id={panelId} role="tabpanel" aria-labelledby={panelId + '-' + activeTab} className={PANEL_CLS}>
          {targetFolderId ? (
            <>
              <div className="mb-3.5 flex items-center justify-between gap-2">
                <div className="flex min-w-0 items-center gap-2 text-[13px] font-semibold text-fg">
                  <FolderOpen className="h-4 w-4 shrink-0 text-accent" />
                  <span className="truncate">项目「{targetFolderName}」共享记忆</span>
                  {folderReadOnly && <Badge tone="warn">只读</Badge>}
                </div>
                {loadingFolder && (
                  <Loader2 className="h-3.5 w-3.5 shrink-0 animate-spin text-fg-faint" />
                )}
              </div>
              <MemoryTierListEditor
                readOnly={folderReadOnly}
                memories={folderMemories}
                onChange={(nextOrUpdater) =>
                  updateActiveFolderMemories(targetFolderId, nextOrUpdater)
                }
                placeholder="例如，主角留银色短发"
                emptyTitle="暂无项目记忆"
              />
            </>
          ) : (
            <EmptyState
              icon={<FolderOpen className="h-5 w-5" />}
              title="当前未进入项目"
            />
          )}
        </div>
      )}

      {/* Scope 3: 当前画布记忆 */}
      {activeTab === 'canvas' && (
        <div id={panelId} role="tabpanel" aria-labelledby={panelId + '-' + activeTab} className={PANEL_CLS}>
          {inCanvas ? (
            <>
              <div className="mb-3.5 flex items-center gap-2 text-[13px] font-semibold text-fg">
                <Layers className="h-4 w-4 shrink-0 text-info" />
                <span className="truncate">画布「{activeCanvasTitle}」专属记忆</span>
                {!canEditActiveCanvas && <Badge tone="warn">只读</Badge>}
              </div>
              <MemoryTierListEditor
                readOnly={!canEditActiveCanvas}
                memories={canvasMemories}
                onChange={updateCanvasMemories}
                placeholder="例如，本集场景为雨夜天台"
                emptyTitle="暂无当前画布记忆"
              />
            </>
          ) : (
            <EmptyState
              icon={<Brain className="h-5 w-5" />}
              title="当前未打开画布"
            />
          )}
        </div>
      )}
    </div>
  );
}
