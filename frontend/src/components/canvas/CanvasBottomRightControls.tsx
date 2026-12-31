import { motionDuration } from '@/lib/motion';
import { generationChoices } from '@/config/agentPreferences';
import { memo, useEffect, useRef, useState } from 'react';
import { useReactFlow, useStore, useStoreApi } from '@xyflow/react';
import {
  HelpCircle,
  Keyboard,
  LayoutGrid,
  Lock,
  Map as MapIcon,
  Maximize2,
  Minus,
  Plus,
  Settings2,
  SlidersHorizontal,
  Unlock,
} from 'lucide-react';
import { CanvasOverflowActions } from './CanvasOverflowActions';
import { IconButton, Kbd, SegmentedControl, Switch } from '@/components/ui';
import { DEFAULT_GENERATION_MODE } from '@/config/agentPreferences';
import { useEscapeLayer } from '@/hooks/useEscapeLayer';
import {
  resolveEffectiveGenerationMode,
  switchGenerationMode,
} from '@/lib/generationModeSync';
import { useI18n } from '@/lib/i18n';
import { LAYERS } from '@/lib/layers';
import { useAuthStore } from '@/store/useAuthStore';
import { useCanvasStore } from '@/store/useCanvasStore';
import { usePreferencesStore } from '@/store/usePreferencesStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import type { GenerationAutonomy } from '@/types/canvas';

export interface CanvasBottomRightControlsProps {
  onAutoLayout?: () => void;
}

const ZoomPercentLabel = memo(function ZoomPercentLabel() {
  const zoomPercent = useStore((s) => Math.round((s.transform[2] || 0.82) * 100));
  return <>{zoomPercent}%</>;
});

export const CanvasBottomRightControls = memo(function CanvasBottomRightControls({
  onAutoLayout,
}: CanvasBottomRightControlsProps = {}) {
  const minimapVisible = useRuntimeStore((s) => s.minimapVisible);
  const setMinimapVisible = useRuntimeStore((s) => s.setMinimapVisible);
  const canvasInteractiveLocked = useRuntimeStore((s) => s.canvasInteractiveLocked);
  const setCanvasInteractiveLocked = useRuntimeStore((s) => s.setCanvasInteractiveLocked);
  const setShortcutsModalOpen = useRuntimeStore((s) => s.setShortcutsModalOpen);
  const openSettingsModal = useRuntimeStore((s) => s.openSettingsModal);

  const canvasSettings = useCanvasStore((s) => s.canvasSettings);
  const updateCanvasSettings = useCanvasStore((s) => s.updateCanvasSettings);
  const canEditActiveCanvas = useCanvasStore((s) => s.canEditActiveCanvas);
  const user = useAuthStore((s) => s.user);
  const prefGenMode = usePreferencesStore((s) => s.generationMode);
  const { t, locale } = useI18n();

  const [settingsOpen, setSettingsOpen] = useState(false);
  const settingsRef = useRef<HTMLDivElement | null>(null);

  const { zoomIn, zoomOut, zoomTo, fitView } = useReactFlow();
  const rfStore = useStoreApi();
  const isCanvasLocked = canvasInteractiveLocked;

  const handleToggleCanvasLock = () => {
    const nextLocked = !canvasInteractiveLocked;
    const nextInteractive = !nextLocked;
    if (nextLocked) {
      // Hiding React Flow's selection box does not deselect controlled nodes or edges.
      const canvas = useCanvasStore.getState();
      canvas.onNodesChange(canvas.nodes.filter(n => n.selected)
        .map(n => ({ type: 'select', id: n.id, selected: false })));
      canvas.onEdgesChange(canvas.edges.filter(e => e.selected)
        .map(e => ({ type: 'select', id: e.id, selected: false })));
    }
    setCanvasInteractiveLocked(nextLocked);
    rfStore.setState({
      nodesDraggable: nextInteractive,
      nodesConnectable: nextInteractive,
      elementsSelectable: nextInteractive,
      ...(nextInteractive ? {} : { nodesSelectionActive: false }),
    });
  };

  useEscapeLayer(
    settingsOpen,
    () => {
      setSettingsOpen(false);
      return true;
    },
    LAYERS.INLINE_POPOVER,
  );

  useEffect(() => {
    if (!settingsOpen) return;
    const onDown = (e: PointerEvent) => {
      if (settingsRef.current && !settingsRef.current.contains(e.target as Node)) {
        setSettingsOpen(false);
      }
    };
    window.addEventListener('pointerdown', onDown, true);
    return () => {
      window.removeEventListener('pointerdown', onDown, true);
    };
  }, [settingsOpen]);

  const currentGenMode: GenerationAutonomy = resolveEffectiveGenerationMode(
    canvasSettings.generation_mode,
    user?.preferences?.generation_mode,
    prefGenMode,
  );
  const agentAppearance = canvasSettings.agent_appearance ?? 'character';
  const agentSound = Boolean(canvasSettings.agent_sound);
  const snapToGrid = Boolean(canvasSettings.snap_to_grid);
  const confirmNodeRemoval = Boolean(canvasSettings.allow_node_lock);

  const handleSetGenMode = async (mode: GenerationAutonomy) => {
    if (mode === currentGenMode) return;
    await switchGenerationMode(mode, {
      syncCanvasFn: updateCanvasSettings,
      prevMode: currentGenMode,
      getFallbackMode: () =>
        resolveEffectiveGenerationMode(
          useCanvasStore.getState().canvasSettings.generation_mode,
          useAuthStore.getState().user?.preferences?.generation_mode,
          DEFAULT_GENERATION_MODE,
        ),
    });
  };

  return (
    <div
      style={{ zIndex: settingsOpen ? LAYERS.INLINE_POPOVER : LAYERS.CANVAS_CHROME }}
      className="pointer-events-auto absolute right-3 bottom-3 flex items-center gap-0.5 rounded-full border border-line-strong/70 lm-floating-tools px-1.5 py-1 select-none"
    >
      {/* Zoom Controls */}
      <IconButton
        size="sm"
        onClick={() => { useRuntimeStore.getState().pauseFollowing(); void zoomOut({ duration: motionDuration(160) }); }}
        title="缩小画布"
        aria-label="缩小画布"
      >
        <Minus className="h-3.5 w-3.5" />
      </IconButton>

      <button
        type="button"
        onClick={() => { useRuntimeStore.getState().pauseFollowing(); void zoomTo(0.82, { duration: motionDuration(200) }); }}
        title="点击重置缩放至 82%"
        className="inline-flex @max-[248px]/stage:hidden h-7 min-w-[44px] items-center justify-center rounded-full px-1.5 text-center text-[12px] font-medium text-fg-muted tabular-nums transition-colors hover:bg-control hover:text-fg cursor-pointer"
      >
        <ZoomPercentLabel />
      </button>

      <IconButton
        size="sm"
        onClick={() => { useRuntimeStore.getState().pauseFollowing(); void zoomIn({ duration: motionDuration(160) }); }}
        title="放大画布"
        aria-label="放大画布"
      >
        <Plus className="h-3.5 w-3.5" />
      </IconButton>

      <IconButton
        size="sm"
        onClick={() => { useRuntimeStore.getState().pauseFollowing(); void fitView({ duration: motionDuration(260), padding: 0.24 }); }}
        title="适应画布"
        aria-label="适应画布"
      >
        <Maximize2 className="h-3.5 w-3.5" />
      </IconButton>

      <span className="mx-0.5 h-4 w-px bg-line @max-[396px]/stage:hidden" />
      <CanvasOverflowActions side="bottom">
      {/* MiniMap Toggle (M) */}
      <IconButton
        size="sm"
        active={minimapVisible}
        onClick={() => setMinimapVisible((v) => !v)}
        title="小地图 (M)"
        aria-label="小地图"
        aria-pressed={minimapVisible}
      >
        <MapIcon className="h-4 w-4" />
      </IconButton>

      {/* Auto Layout */}
      {canEditActiveCanvas && (
        <IconButton
          size="sm"
          onClick={() => onAutoLayout?.()}
          title={t.canvas.autoLayout}
          aria-label={t.canvas.autoLayout}
        >
          <LayoutGrid className="h-4 w-4" />
        </IconButton>
      )}

      {/* Canvas Interactivity Lock */}
      {canEditActiveCanvas && (
        <IconButton
          size="sm"
          active={isCanvasLocked}
          onClick={handleToggleCanvasLock}
          title={isCanvasLocked ? '解锁拖拽、选取和连线' : '锁定拖拽、选取和连线'}
          aria-label={isCanvasLocked ? '解锁拖拽、选取和连线' : '锁定拖拽、选取和连线'}
          aria-pressed={isCanvasLocked}
        >
          {isCanvasLocked ? <Lock className="h-4 w-4" /> : <Unlock className="h-4 w-4" />}
        </IconButton>
      )}

      {/* Canvas Preferences Popover */}
      <div ref={settingsRef} className="relative flex items-center @max-[396px]/stage:static">
        <IconButton
          size="sm"
          active={settingsOpen}
          onClick={() => setSettingsOpen((v) => !v)}
          title="画布偏好"
          aria-label="画布偏好"
          aria-expanded={settingsOpen}
        >
          <Settings2 className="h-4 w-4" />
        </IconButton>

        {settingsOpen && (
          <div
            style={{ zIndex: LAYERS.INLINE_POPOVER }}
            className="lumen-anim-popover-up absolute right-0 bottom-[calc(100%+10px)] w-[308px] max-w-[calc(var(--lumen-stage-w,100vw)-28px)] max-h-[calc(100vh-180px)] overflow-y-auto rounded-[18px] border border-line-strong/80 bg-elevated/96 p-4 text-[12px] text-fg shadow-lm-lg backdrop-blur-2xl"
          >
            <div className="mb-2.5 px-0.5 text-[13px] font-semibold text-fg">画布偏好</div>

            {canEditActiveCanvas ? (
              <div className="space-y-2">
                {/* Card 1: 视图与画布辅助 */}
                <div className="space-y-2 rounded-[10px] border border-line bg-panel p-2.5">
                  <div className="text-[11px] font-medium text-fg-faint">视图与画布辅助</div>

                  <div className="flex items-center justify-between gap-2">
                    <span className="text-[12px] text-fg">网格吸附对齐</span>
                    <Switch
                      size="sm"
                      checked={snapToGrid}
                      onChange={(next) => void updateCanvasSettings({ snap_to_grid: next })}
                      ariaLabel="网格吸附对齐"
                    />
                  </div>

                  <div className="flex items-center justify-between gap-2">
                    <span className="text-[12px] text-fg">删除节点前确认</span>
                    <Switch
                      size="sm"
                      checked={confirmNodeRemoval}
                      onChange={(next) => void updateCanvasSettings({ allow_node_lock: next })}
                      ariaLabel="删除节点前确认"
                    />
                  </div>
                </div>

                {/* Card 2: Agent 协同策略 */}
                <div className="space-y-2.5 rounded-[10px] border border-line bg-panel p-2.5">
                  <div className="text-[11px] font-medium text-fg-faint">Agent 协同策略</div>

                  <div className="space-y-1">
                    <div className="text-[12px] text-fg-muted">{locale === 'en' ? 'Canvas generation' : locale === 'zh-TW' ? '此畫布 · 生成方式' : '本画布 · 生成方式'}</div>
                    <SegmentedControl<GenerationAutonomy>
                      ariaLabel={locale === 'en' ? 'Canvas generation' : locale === 'zh-TW' ? '此畫布 · 生成方式' : '本画布 · 生成方式'}
                      size="sm"
                      fullWidth
                      value={currentGenMode}
                      onChange={(mode) => void handleSetGenMode(mode)}
                      options={generationChoices(locale)}
                    />
                  </div>

                  <div className="space-y-1">
                    <div className="text-[12px] text-fg-muted">节点协作标记</div>
                    <SegmentedControl<'character' | 'dot'>
                      ariaLabel="节点协作标记"
                      size="sm"
                      fullWidth
                      value={agentAppearance === 'dot' ? 'dot' : 'character'}
                      onChange={(val) => void updateCanvasSettings({ agent_appearance: val })}
                      options={[
                        { value: 'character', label: '徽章' },
                        { value: 'dot', label: '圆点' },
                      ]}
                    />
                  </div>

                  <div className="flex items-center justify-between gap-2 pt-0.5">
                    <span className="text-[12px] text-fg">完成提示音</span>
                    <Switch
                      size="sm"
                      checked={agentSound}
                      onChange={(next) => void updateCanvasSettings({ agent_sound: next })}
                      ariaLabel="完成提示音"
                    />
                  </div>
                </div>
              </div>
            ) : (
              <div className="rounded-[10px] border border-line bg-panel px-3 py-2 text-[12px] text-fg-muted">
                只读画布，无法修改设置
              </div>
            )}

            {/* Footer Links */}
            <div className="mt-2 space-y-0.5 border-t border-line pt-2">
              <button
                type="button"
                onClick={() => {
                  setSettingsOpen(false);
                  openSettingsModal(true, 'preferences');
                }}
                className="flex h-8 w-full items-center justify-between gap-2 rounded-[8px] px-2 text-left text-[12px] text-fg-muted transition-colors hover:bg-hover hover:text-fg cursor-pointer"
              >
                <span className="inline-flex items-center gap-2">
                  <SlidersHorizontal className="h-3.5 w-3.5 text-fg-faint" />
                  <span>全局偏好与记忆</span>
                </span>
                <Kbd>P</Kbd>
              </button>

              <button
                type="button"
                onClick={() => {
                  setSettingsOpen(false);
                  setShortcutsModalOpen(true);
                }}
                className="flex h-8 w-full items-center justify-between gap-2 rounded-[8px] px-2 text-left text-[12px] text-fg-muted transition-colors hover:bg-hover hover:text-fg cursor-pointer"
              >
                <span className="inline-flex items-center gap-2">
                  <Keyboard className="h-3.5 w-3.5 text-fg-faint" />
                  <span>快捷键列表</span>
                </span>
                <Kbd>?</Kbd>
              </button>
            </div>
          </div>
        )}
      </div>

      {/* Direct Shortcuts (?) Trigger */}
      <IconButton
        size="sm"
        onClick={() => setShortcutsModalOpen(true)}
        title="快捷键列表 (?)"
        aria-label="快捷键列表"
      >
        <HelpCircle className="h-4 w-4" />
      </IconButton>
      </CanvasOverflowActions>
    </div>
  );
});
