import { memo, useEffect, useMemo, useRef, useState } from 'react';
import { useStore, useStoreApi } from '@xyflow/react';
import {
  ChevronDown,
  Clapperboard,
  Copy,
  FileText,
  Folder,
  GitMerge,
  Image as ImageIcon,
  LayoutTemplate,
  Music,
  Trash2,
  Video,
} from 'lucide-react';
import { Button, IconButton, Tooltip } from '@/components/ui';
import { useEscapeLayer } from '@/hooks/useEscapeLayer';
import { LAYERS } from '@/lib/layers';
import { useCanvasStore } from '@/store/useCanvasStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import type { NodeModality } from '@/types/canvas';

interface MultiSelectToolbarProps {
  isDragging: boolean;
}

const FAN_IN_ITEMS: readonly {
  mod: NodeModality;
  label: string;
  dotColor: string;
  icon: typeof ImageIcon;
}[] = [
  { mod: 'image', label: '汇总生图', dotColor: 'var(--lm-mod-image)', icon: ImageIcon },
  { mod: 'video', label: '汇总生视频', dotColor: 'var(--lm-mod-video)', icon: Video },
  { mod: 'audio', label: '汇总生音频', dotColor: 'var(--lm-mod-audio)', icon: Music },
  { mod: 'text', label: '汇总生文稿', dotColor: 'var(--lm-mod-text)', icon: FileText },
];

export const MultiSelectToolbar = memo(function MultiSelectToolbar({
  isDragging,
}: MultiSelectToolbarProps) {
  // Primitive selection signature ignores node position — zero re-renders during single or multi-node drag!
  const selSig = useCanvasStore((s) => {
    let groupMetaSig = '';
    let selectedGroupCount = 0;
    for (const n of s.nodes) {
      if (n.type === 'groupNode') {
        if (n.selected) selectedGroupCount += 1;
        groupMetaSig += `${n.id}:${n.selected ? '1' : '0'}:${(n.data.memberNodeIds ?? []).join(',')};`;
      }
    }
    let count = 0;
    let sig = '';
    for (const n of s.nodes) {
      if (n.selected && !n.hidden && n.type === 'mediaNode') {
        count += 1;
        const hasMedia = n.data.output?.url ? '1' : '0';
        sig += `${n.id}:${n.type}:${n.data.modality}:${hasMedia}|`;
      }
    }
    return count >= 1 || selectedGroupCount >= 2
      ? `${count}:${selectedGroupCount}#${sig}#${groupMetaSig}`
      : '';
  });

  const groupSelectedNodes = useCanvasStore((s) => s.groupSelectedNodes);
  const fanInDownstreamNode = useCanvasStore((s) => s.fanInDownstreamNode);
  const removeNodes = useCanvasStore((s) => s.removeNodes);
  const copyNodes = useCanvasStore((s) => s.copyNodes);
  const canEditActiveCanvas = useCanvasStore((s) => s.canEditActiveCanvas);
  const openStoryboardPlayer = useRuntimeStore((s) => s.openStoryboardPlayer);
  const canvasToolMode = useRuntimeStore((s) => s.canvasToolMode);
  const hasRefPickSession = useRuntimeStore((s) => Boolean(s.refPickSession));
  const isHiddenByToolMode = canvasToolMode !== 'select' || hasRefPickSession;

  const rfStore = useStoreApi();
  const userSelectionActive = useStore((s) => s.userSelectionActive);
  const nodesSelectionActive = useStore((s) => s.nodesSelectionActive);

  const [fanInOpen, setFanInOpen] = useState(false);
  const fanInRef = useRef<HTMLDivElement | null>(null);

  const {
    selectedIds,
    ungroupedSelectedIds,
    includedWholeGroupIds,
    emptySelectedGroupIds,
    hasPartialGroup,
  } = useMemo(() => {
    if (!selSig) {
      return {
        selectedIds: [] as string[],
        ungroupedSelectedIds: [] as string[],
        includedWholeGroupIds: [] as string[],
        emptySelectedGroupIds: [] as string[],
        hasPartialGroup: false,
      };
    }

    const allNodes = useCanvasStore.getState().nodes;
    const visContentNodes = allNodes.filter((n) => !n.hidden && n.type === 'mediaNode');
    const visContentSet = new Set(visContentNodes.map((n) => n.id));
    const selVis = visContentNodes.filter((n) => Boolean(n.selected));
    const selVisSet = new Set(selVis.map((n) => n.id));

    const allGroupedMemberIds = new Set<string>();
    const wholeGrpIds: string[] = [];
    const emptyGrpIds: string[] = [];
    let partialGroupDetected = false;

    for (const nd of allNodes) {
      if (nd.type === 'groupNode') {
        const visMembers = (nd.data.memberNodeIds ?? []).filter((mid) => visContentSet.has(mid));
        for (const mid of visMembers) allGroupedMemberIds.add(mid);

        if (visMembers.length === 0) {
          if (nd.selected) emptyGrpIds.push(nd.id);
          continue;
        }

        let inSelCount = 0;
        for (const mid of visMembers) {
          if (selVisSet.has(mid)) inSelCount += 1;
        }

        if (inSelCount === visMembers.length) {
          wholeGrpIds.push(nd.id);
        } else if (inSelCount > 0) {
          partialGroupDetected = true;
        }
      }
    }

    return {
      selectedIds: selVis.map((n) => n.id),
      ungroupedSelectedIds: selVis.filter((n) => !allGroupedMemberIds.has(n.id)).map((n) => n.id),
      includedWholeGroupIds: wholeGrpIds,
      emptySelectedGroupIds: emptyGrpIds,
      hasPartialGroup: partialGroupDetected,
    };
  }, [selSig]);

  const totalSelectedCount = selectedIds.length + emptySelectedGroupIds.length;
  // Activate box & floating toolbar for >=2 selected items OR a 1-node left-mouse marquee selection
  const isBoxActive =
    !userSelectionActive &&
    (totalSelectedCount >= 2 || (selectedIds.length === 1 && nodesSelectionActive));

  // Subscribe to viewport transform ONLY when selection box is active
  const viewportSig = useStore((s) =>
    isBoxActive ? `${s.transform[0]},${s.transform[1]},${s.transform[2]}` : '',
  );

  // Sync React Flow's `.react-flow__nodesselection-rect`:
  // - >=2 items: ensure box is visible
  // - 0 items: ensure box is hidden
  // - 1 item: preserve React Flow's native state (true when marquee-selected, false when clicked)
  useEffect(() => {
    if (userSelectionActive) return;
    if (totalSelectedCount === 0) {
      setFanInOpen(false);
      if (rfStore.getState().nodesSelectionActive) {
        rfStore.setState({ nodesSelectionActive: false });
      }
    } else if (totalSelectedCount >= 2) {
      if (!rfStore.getState().nodesSelectionActive) {
        rfStore.setState({ nodesSelectionActive: true });
      }
    }
  }, [totalSelectedCount, userSelectionActive, nodesSelectionActive, rfStore]);

  useEffect(() => {
    if (isHiddenByToolMode && fanInOpen) {
      setFanInOpen(false);
    }
  }, [isHiddenByToolMode, fanInOpen]);

  // Outside-click & Escape close for `[汇总衍生 ▾]` menu
  useEscapeLayer(
    fanInOpen && !isHiddenByToolMode,
    () => {
      setFanInOpen(false);
      return true;
    },
    LAYERS.INLINE_POPOVER,
  );

  useEffect(() => {
    if (!fanInOpen) return;
    const onDown = (e: PointerEvent) => {
      const target = e.target as Node | null;
      if (fanInRef.current && target && !fanInRef.current.contains(target)) {
        setFanInOpen(false);
      }
    };
    window.addEventListener('pointerdown', onDown, true);
    return () => {
      window.removeEventListener('pointerdown', onDown, true);
    };
  }, [fanInOpen]);

  // Hide floating toolbar while actively drawing marquee, dragging nodes, or in non-select / ref-pick modes
  if (!isBoxActive || isDragging || isHiddenByToolMode) return null;

  // Compute screen-space bounding box matching `.react-flow__nodesselection-rect` (padding: 14px 18px)
  void viewportSig;
  const { nodeLookup, transform } = rfStore.getState();
  const [tx, ty, zoom] = transform;

  let minX = Infinity;
  let minY = Infinity;
  let maxX = -Infinity;
  let maxY = -Infinity;

  const boundingIds = [...selectedIds, ...includedWholeGroupIds, ...emptySelectedGroupIds];

  for (const id of boundingIds) {
    const internal = nodeLookup.get(id);
    if (internal) {
      const nx = internal.internals.positionAbsolute.x;
      const ny = internal.internals.positionAbsolute.y;
      const nw = internal.measured.width ?? 260;
      const nh = internal.measured.height ?? 240;
      if (nx < minX) minX = nx;
      if (ny < minY) minY = ny;
      if (nx + nw > maxX) maxX = nx + nw;
      if (ny + nh > maxY) maxY = ny + nh;
    }
  }

  if (!Number.isFinite(minX)) {
    for (const nd of useCanvasStore.getState().nodes) {
      if (boundingIds.includes(nd.id)) {
        minX = Math.min(minX, nd.position.x);
        minY = Math.min(minY, nd.position.y);
        maxX = Math.max(maxX, nd.position.x + 260);
        maxY = Math.max(maxY, nd.position.y + 240);
      }
    }
  }

  if (!Number.isFinite(minX)) return null;

  const boxLeft = minX * zoom + tx - 18 * zoom;
  const boxRight = maxX * zoom + tx + 18 * zoom;
  const boxTop = minY * zoom + ty - 14 * zoom;

  const rfRect =
    typeof document !== 'undefined'
      ? document.querySelector('.react-flow')?.getBoundingClientRect()
      : null;
  const stageW = rfRect?.width || (typeof window !== 'undefined' ? window.innerWidth : 1280);
  const rawPillLeft = (boxLeft + boxRight) / 2;
  const pillLeft = Math.max(180, Math.min(rawPillLeft, Math.max(180, stageW - 180)));
  const pillTop = Math.max(54, boxTop - 48);

  const canCopy = selectedIds.length >= 1;
  const canGroup = canEditActiveCanvas && ungroupedSelectedIds.length >= 2;
  const canSaveTemplate = canEditActiveCanvas && selectedIds.length >= 2;
  const canDelete = canEditActiveCanvas && !hasPartialGroup && totalSelectedCount > 0;
  const canFanIn = canEditActiveCanvas && selectedIds.length >= 2;

  let playableSelectedVideoCount = 0;
  if (selectedIds.length >= 2) {
    const selSet = new Set(selectedIds);
    for (const nd of useCanvasStore.getState().nodes) {
      if (nd.type === 'mediaNode' && selSet.has(nd.id) && nd.data.modality === 'video') {
        const url = nd.data.output?.url || '';
        const mime = nd.data.output?.mime_type || '';
        if (url && (mime.startsWith('video/') || /\.(mp4|mov|webm)(\?|$)/i.test(url))) {
          playableSelectedVideoCount += 1;
        }
      }
    }
  }
  const canStoryboard = selectedIds.length >= 2 && playableSelectedVideoCount >= 1;

  const handleCopy = () => {
    if (!canCopy) return;
    const count = copyNodes(selectedIds);
    if (count > 0) {
      useRuntimeStore.getState().showToast(`已复制 ${count} 个节点`, 'info');
    }
  };

  const handleGroup = () => {
    if (!canGroup) return;
    rfStore.setState({ nodesSelectionActive: false });
    groupSelectedNodes(ungroupedSelectedIds);
  };

  const handleSaveSelectionTemplate = () => {
    if (!canSaveTemplate) return;
    useRuntimeStore.getState().openSaveTemplateModal(selectedIds);
  };

  const handleDeleteSelection = () => {
    if (!canDelete) return;
    rfStore.setState({ nodesSelectionActive: false });
    const idsToDelete = Array.from(
      new Set([...selectedIds, ...includedWholeGroupIds, ...emptySelectedGroupIds]),
    );
    removeNodes(idsToDelete);
  };

  if (!canStoryboard && !canCopy && !canGroup && !canSaveTemplate && !canDelete && !canFanIn) {
    return null;
  }

  return (
    <div
      style={{
        left: pillLeft,
        top: pillTop,
        zIndex: fanInOpen ? LAYERS.INLINE_POPOVER : LAYERS.CANVAS_FLOATING,
      }}
      className="lumen-anim-pill-float pointer-events-auto absolute flex -translate-x-1/2 items-center gap-1 rounded-[10px] border border-line-strong bg-elevated/95 p-1 shadow-lm-md backdrop-blur-md"
    >
      {canStoryboard && (
        <>
          <Button
            size="sm"
            variant="primary"
            icon={<Clapperboard className="h-3.5 w-3.5" />}
            onClick={() => openStoryboardPlayer(selectedIds)}
          >
            分镜连播 / 合成
          </Button>
          {(canCopy || canGroup || canSaveTemplate || canDelete || canFanIn) && (
            <div className="mx-0.5 h-4 w-px bg-line" />
          )}
        </>
      )}

      {canCopy && (
        <Tooltip label="复制" shortcut="Ctrl+C">
          <IconButton size="sm" aria-label="复制" onClick={handleCopy}>
            <Copy className="h-3.5 w-3.5" />
          </IconButton>
        </Tooltip>
      )}

      {canGroup && (
        <Tooltip label="编组" shortcut="Ctrl+G">
          <IconButton size="sm" aria-label="编组" onClick={handleGroup}>
            <Folder className="h-3.5 w-3.5" />
          </IconButton>
        </Tooltip>
      )}

      {canSaveTemplate && (
        <Tooltip label="存为工作流模板">
          <button
            type="button"
            onClick={handleSaveSelectionTemplate}
            aria-label="存为模板"
            className="inline-flex h-7 items-center gap-1.5 rounded-[7px] px-2 text-[12px] font-medium text-fg-muted hover:bg-hover hover:text-fg cursor-pointer"
          >
            <LayoutTemplate className="h-3.5 w-3.5" />
            <span>存为模板</span>
          </button>
        </Tooltip>
      )}

      {canDelete && (
        <Tooltip label="删除" shortcut="Del">
          <IconButton size="sm" tone="danger" aria-label="删除" onClick={handleDeleteSelection}>
            <Trash2 className="h-3.5 w-3.5" />
          </IconButton>
        </Tooltip>
      )}

      {canFanIn && (
        <>
          {(canCopy || canGroup || canSaveTemplate || canDelete) && (
            <div className="mx-0.5 h-4 w-px bg-line" />
          )}
          <div ref={fanInRef} className="relative">
            <button
              type="button"
              onClick={() => setFanInOpen((v) => !v)}
              aria-expanded={fanInOpen}
              className={`inline-flex h-7 items-center gap-1 rounded-[7px] border px-2 text-[12px] font-medium cursor-pointer ${
                fanInOpen
                  ? 'border-accent/40 bg-accent-soft text-accent'
                  : 'border-line bg-control text-fg hover:border-line-strong hover:bg-hover'
              }`}
            >
              <GitMerge className="h-3.5 w-3.5 text-accent" />
              <span>汇总衍生</span>
              <ChevronDown
                className={`h-3 w-3 text-fg-faint transition-transform duration-150 ${
                  fanInOpen ? 'rotate-180' : ''
                }`}
              />
            </button>

            {fanInOpen && (
              <div
                style={{ zIndex: LAYERS.INLINE_POPOVER }}
                className="lumen-anim-popover-tr absolute top-full right-0 mt-1.5 w-[152px] rounded-[10px] border border-line-strong bg-elevated p-1 text-[12px] text-fg shadow-lm-lg"
              >
                {FAN_IN_ITEMS.map((it) => {
                  const Icon = it.icon;
                  return (
                    <button
                      key={it.mod}
                      type="button"
                      onClick={() => {
                        setFanInOpen(false);
                        rfStore.setState({ nodesSelectionActive: false });
                        fanInDownstreamNode(selectedIds, it.mod);
                      }}
                      className="flex h-8 w-full items-center gap-2 rounded-[7px] px-2.5 text-left text-fg-muted hover:bg-hover hover:text-fg cursor-pointer"
                    >
                      <span
                        style={{ backgroundColor: it.dotColor }}
                        className="h-1.5 w-1.5 shrink-0 rounded-full"
                      />
                      <Icon className="h-3.5 w-3.5 shrink-0" />
                      <span>{it.label}</span>
                    </button>
                  );
                })}
              </div>
            )}
          </div>
        </>
      )}
    </div>
  );
});
