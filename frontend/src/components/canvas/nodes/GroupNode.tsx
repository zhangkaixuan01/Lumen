import { getCanvasEpoch } from '@/store/canvasSession';
import { getSessionGeneration } from '@/store/useNavigationStore';
import { watchGroupWrites, groupInputs, groupNodeBusy } from './groupExecution';
import { memo, useEffect, useMemo, useRef, useState } from 'react';
import { NodeResizer, NodeToolbar, Position, useStore, type NodeProps } from '@xyflow/react';
import {
  Check,
  Clapperboard,
  LayoutGrid,
  Loader2,
  Play,
  Trash2,
  Ungroup,
  Workflow,
} from 'lucide-react';
import { ConfirmDialogModal } from '@/components/common/ConfirmDialogModal';
import { Button } from '@/components/ui';
import { isSeedAudio15Model } from '@/config/models';
import { useEscapeLayer } from '@/hooks/useEscapeLayer';
import { createTemplateApi, executeNodeDirect } from '@/lib/api';
import { nodeSize } from '@/lib/flowGeometry';
import {
  abortGroupWave,
  finishGroupWave,
  isGroupWaveRunning,
  makeGroupWaveKey,
  startGroupWave,
  useGroupWaveStore,
} from '@/lib/groupWaveManager';
import { LAYERS } from '@/lib/layers';
import { isPlayableCanvasVideoNode } from '@/lib/mediaTools';
import { serializeTemplateGraphData } from '@/lib/templateSerializer';
import { mergeActiveCharacterCards, useCanvasStore } from '@/store/useCanvasStore';
import { type NodeRuntimeInfo, useRuntimeStore } from '@/store/useRuntimeStore';
import { useTeamStore } from '@/store/useTeamStore';
import type { LumenGroupNode, LumenMediaNode } from '@/types/canvas';

const GROUP_COLOR_THEMES: Record<
  string,
  {
    label: string;
    swatchCls: string;
    boxUnselected: string;
    boxSelected: string;
  }
> = {
  slate: {
    label: '默认',
    swatchCls: 'border-fg-faint bg-control',
    boxUnselected:
      'border-fg-faint/45 bg-panel/75 hover:border-fg-faint/65 dark:border-line-strong dark:bg-panel/45 dark:hover:border-fg-faint/55',
    boxSelected: 'border-accent bg-panel/85 shadow-lm-sm dark:bg-panel/65',
  },
  blue: {
    label: '海蓝',
    swatchCls: 'border-sky-500 bg-sky-500/35 dark:border-sky-400',
    boxUnselected:
      'border-sky-500/55 bg-sky-500/[0.06] hover:border-sky-600/75 dark:border-sky-400/30 dark:bg-sky-500/[0.07] dark:hover:border-sky-400/45',
    boxSelected:
      'border-sky-600/85 bg-sky-500/[0.10] dark:border-sky-400/65 dark:bg-sky-500/[0.11]',
  },
  emerald: {
    label: '翠绿',
    swatchCls: 'border-emerald-500 bg-emerald-500/35 dark:border-emerald-400',
    boxUnselected:
      'border-emerald-500/55 bg-emerald-500/[0.06] hover:border-emerald-600/75 dark:border-emerald-400/30 dark:bg-emerald-500/[0.07] dark:hover:border-emerald-400/45',
    boxSelected:
      'border-emerald-600/85 bg-emerald-500/[0.10] dark:border-emerald-400/65 dark:bg-emerald-500/[0.11]',
  },
  amber: {
    label: '琥珀',
    swatchCls: 'border-amber-500 bg-amber-500/35 dark:border-amber-400',
    boxUnselected:
      'border-amber-500/60 bg-amber-500/[0.07] hover:border-amber-600/80 dark:border-amber-400/30 dark:bg-amber-500/[0.07] dark:hover:border-amber-400/45',
    boxSelected:
      'border-amber-600/85 bg-amber-500/[0.11] dark:border-amber-400/65 dark:bg-amber-500/[0.11]',
  },
  rose: {
    label: '绯红',
    swatchCls: 'border-rose-500 bg-rose-500/35 dark:border-rose-400',
    boxUnselected:
      'border-rose-500/55 bg-rose-500/[0.06] hover:border-rose-600/75 dark:border-rose-400/30 dark:bg-rose-500/[0.07] dark:hover:border-rose-400/45',
    boxSelected:
      'border-rose-600/85 bg-rose-500/[0.10] dark:border-rose-400/65 dark:bg-rose-500/[0.11]',
  },
  violet: {
    label: '鸢尾紫',
    swatchCls: 'border-violet-500 bg-violet-500/35 dark:border-violet-400',
    boxUnselected:
      'border-violet-500/55 bg-violet-500/[0.06] hover:border-violet-600/75 dark:border-violet-400/30 dark:bg-violet-500/[0.07] dark:hover:border-violet-400/45',
    boxSelected:
      'border-violet-600/85 bg-violet-500/[0.10] dark:border-violet-400/65 dark:bg-violet-500/[0.11]',
  },
};

function groupMembers(groupId: string): LumenMediaNode[] {
  const { nodes: allNodes } = useCanvasStore.getState();
  const grp = allNodes.find((n) => n.id === groupId);
  if (!grp || grp.type !== 'groupNode') return [];

  let inside: LumenMediaNode[];
  if (grp.data.memberNodeIds && grp.data.memberNodeIds.length > 0) {
    const memberSet = new Set(grp.data.memberNodeIds);
    inside = allNodes.filter(
      (n): n is LumenMediaNode => n.type === 'mediaNode' && !n.hidden && memberSet.has(n.id),
    );
  } else {
    const w = Number(grp.style?.width ?? 560);
    const h = Number(grp.style?.height ?? 340);
    inside = allNodes.filter(
      (n): n is LumenMediaNode =>
        n.type === 'mediaNode' &&
        !n.hidden &&
        n.position.x >= grp.position.x - 20 &&
        n.position.x <= grp.position.x + w &&
        n.position.y >= grp.position.y - 20 &&
        n.position.y <= grp.position.y + h,
    );
  }

  return inside;
}

function collectGroupMediaNodes(groupId: string): LumenMediaNode[] {
  const inside = groupMembers(groupId);
  if (inside.length <= 1) return inside;
  const { edges: allEdges } = useCanvasStore.getState();

  // Topological sort so upstream nodes inside the group execute first
  const idSet = new Set(inside.map((n) => n.id));
  const inDeg = new Map<string, number>();
  const adj = new Map<string, string[]>();
  for (const n of inside) {
    inDeg.set(n.id, 0);
    adj.set(n.id, []);
  }
  for (const e of allEdges) {
    if (idSet.has(e.source) && idSet.has(e.target)) {
      adj.get(e.source)?.push(e.target);
      inDeg.set(e.target, (inDeg.get(e.target) ?? 0) + 1);
    }
  }
  const queue = inside.filter((n) => (inDeg.get(n.id) ?? 0) === 0).map((n) => n.id);
  const orderedIds: string[] = [];
  while (queue.length > 0) {
    const cur = queue.shift()!;
    orderedIds.push(cur);
    for (const nxt of adj.get(cur) ?? []) {
      const d = (inDeg.get(nxt) ?? 1) - 1;
      inDeg.set(nxt, d);
      if (d === 0) queue.push(nxt);
    }
  }
  const byId = new Map(inside.map((n) => [n.id, n]));
  const result: LumenMediaNode[] = [];
  for (const oid of orderedIds) {
    const item = byId.get(oid);
    if (item) {
      result.push(item);
      byId.delete(oid);
    }
  }
  for (const rem of byId.values()) result.push(rem);
  return result;
}

function isNonExecutableReferenceNode(node: LumenMediaNode): boolean {
  if (node.data.locked) return true;
  if (Boolean(node.data.params?.is_uploaded) && !node.data.prompt?.trim()) return true;
  // Static authored text cards (manual script/notes with no generation prompt) act as upstream text references
  if (
    node.data.modality === 'text' &&
    !node.data.prompt?.trim() &&
    Boolean(node.data.output?.text?.trim())
  ) {
    return true;
  }
  return false;
}

/**
 * Partition executable group media nodes into topological waves (L0, L1, ...)
 * so upstream waves finish before downstream dependent nodes execute, while nodes in the same wave run in parallel.
 */
function collectGroupTopologicalWaves(groupId: string): LumenMediaNode[][] {
  const allInside = collectGroupMediaNodes(groupId).filter((n) => !isNonExecutableReferenceNode(n));
  if (allInside.length === 0) return [];
  if (allInside.length === 1) return [allInside];

  const { edges: allEdges } = useCanvasStore.getState();
  const idSet = new Set(allInside.map((n) => n.id));
  const byId = new Map(allInside.map((n) => [n.id, n]));
  const inDeg = new Map<string, number>();
  const adj = new Map<string, string[]>();

  for (const n of allInside) {
    inDeg.set(n.id, 0);
    adj.set(n.id, []);
  }
  for (const e of allEdges) {
    if (idSet.has(e.source) && idSet.has(e.target) && e.source !== e.target) {
      adj.get(e.source)?.push(e.target);
      inDeg.set(e.target, (inDeg.get(e.target) ?? 0) + 1);
    }
  }

  let currentWaveIds = allInside
    .filter((n) => (inDeg.get(n.id) ?? 0) === 0)
    .map((n) => n.id);
  const visited = new Set<string>();
  const waves: LumenMediaNode[][] = [];

  while (currentWaveIds.length > 0) {
    const waveNodes: LumenMediaNode[] = [];
    const nextWaveIds: string[] = [];

    for (const nid of currentWaveIds) {
      if (visited.has(nid)) continue;
      visited.add(nid);
      const item = byId.get(nid);
      if (item) waveNodes.push(item);

      for (const nxt of adj.get(nid) ?? []) {
        const nextDeg = (inDeg.get(nxt) ?? 1) - 1;
        inDeg.set(nxt, nextDeg);
        if (nextDeg === 0 && !visited.has(nxt)) {
          nextWaveIds.push(nxt);
        }
      }
    }

    if (waveNodes.length > 0) {
      waves.push(waveNodes);
    }
    currentWaveIds = nextWaveIds;
  }

  // Fallback for any cycle-participating nodes
  const remaining = allInside.filter((n) => !visited.has(n.id));
  if (remaining.length > 0) {
    waves.push(remaining);
  }

  return waves;
}

function waitForWaveSettlement(
  nodeIds: string[],
  originCanvasId: string | null,
  signal?: AbortSignal,
  timeoutMs = 600_000,
): Promise<void> {
  if (nodeIds.length === 0 || signal?.aborted) return Promise.resolve();
  return new Promise((resolve) => {
    const started = Date.now();
    const finish = () => {
      window.clearInterval(timer);
      signal?.removeEventListener('abort', onAbort);
      resolve();
    };
    const onAbort = () => {
      finish();
    };
    const timer = window.setInterval(() => {
      const cvsState = useCanvasStore.getState();
      if (signal?.aborted || (originCanvasId && cvsState.activeCanvasId !== originCanvasId)) {
        finish();
        return;
      }
      const liveNodeIdSet = new Set(
        cvsState.nodes.filter((n) => !n.hidden).map((n) => n.id),
      );
      const rtMap = useRuntimeStore.getState().nodeRuntime;
      const allSettled = nodeIds.every((nid) => {
        // Treat deleted or cancelled/reset nodes as settled immediately instead of waiting until timeout
        if (!liveNodeIdSet.has(nid)) return true;
        const st = rtMap[nid]?.status;
        return st === 'done' || st === 'failed' || st === 'idle';
      });
      if (allSettled || Date.now() - started >= timeoutMs) {
        finish();
      }
    }, 350);
    signal?.addEventListener('abort', onAbort, { once: true });
  });
}

function GroupNodeComponent({ id, data, selected, dragging }: NodeProps<LumenGroupNode>) {
  const activeCanvasId = useCanvasStore((s) => s.activeCanvasId);
  const canEditActiveCanvas = useCanvasStore((s) => s.canEditActiveCanvas);
  const ungroupNode = useCanvasStore((s) => s.ungroupNode);
  const deleteGroupWithMembers = useCanvasStore((s) => s.deleteGroupWithMembers);
  const arrangeGroupNodes = useCanvasStore((s) => s.arrangeGroupNodes);
  const updateGroupData = useCanvasStore((s) => s.updateGroupData);
  const persistGroupBounds = useCanvasStore((s) => s.persistGroupBounds);
  const graphMetaVersion = useCanvasStore((s) => s.graphMetaVersion);
  const hasOtherSelected = useMemo(() => {
    void graphMetaVersion;
    if (!selected) return false;
    return useCanvasStore
      .getState()
      .nodes.some((n) => n.id !== id && Boolean(n.selected) && !n.hidden);
  }, [selected, id, graphMetaVersion]);
  const userSelectionActive = useStore((s) => s.userSelectionActive);
  const nodesSelectionActive = useStore((s) => s.nodesSelectionActive);

  const isHighlighted = useRuntimeStore((s) => s.highlightedNodeId === id);
  const isFlashing = useRuntimeStore((s) => Boolean(s.flashingNodeIds[id]));
  const isRefPicking = useRuntimeStore((s) => Boolean(s.refPickSession));
  const setNodeRuntime = useRuntimeStore((s) => s.setNodeRuntime);
  const setComposerBanner = useRuntimeStore((s) => s.setComposerBanner);
  const openStoryboardPlayer = useRuntimeStore((s) => s.openStoryboardPlayer);

  // Lifted wave running state — survives viewport virtualization unmount/remount!
  const waveKey = makeGroupWaveKey(activeCanvasId, id);
  const runningGroup = useGroupWaveStore((s) => Boolean(s.runningGroupIds[waveKey]));

  // Derive playable video IDs inside this group via graphMetaVersion — 0 drag-frame scans!
  const groupVideoIdsCsv = useMemo(() => {
    void graphMetaVersion;
    const memberIds = data.memberNodeIds;
    if (!memberIds || memberIds.length < 2) return '';
    const memberSet = new Set(memberIds);
    const ids: string[] = [];
    const nodes = useCanvasStore.getState().nodes;
    for (let i = 0; i < nodes.length; i += 1) {
      const n = nodes[i];
      if (memberSet.has(n.id) && isPlayableCanvasVideoNode(n)) {
        ids.push(n.id);
      }
    }
    return ids.length >= 2 ? ids.join(',') : '';
  }, [graphMetaVersion, data.memberNodeIds]);

  const [hovered, setHovered] = useState(false);
  const [editing, setEditing] = useState(false);
  const [titleVal, setTitleVal] = useState(data.title || '新建组');
  const [activePopover, setActivePopover] = useState<'color' | 'run' | 'template' | null>(null);
  const [tplName, setTplName] = useState('');
  const [tplDesc, setTplDesc] = useState('');
  const [savingTpl, setSavingTpl] = useState(false);
  const [confirmDeleteGroupOpen, setConfirmDeleteGroupOpen] = useState(false);

  const groupBoxRef = useRef<HTMLDivElement | null>(null);
  const toolbarRef = useRef<HTMLDivElement | null>(null);
  const cancellingRef = useRef(false);
  const editingRef = useRef(false);
  const titleValRef = useRef(data.title || '新建组');
  const latestServerTitleRef = useRef(data.title || '新建组');

  editingRef.current = editing;
  titleValRef.current = titleVal;
  latestServerTitleRef.current = data.title || '新建组';

  useEffect(() => {
    return () => {
      if (editingRef.current && !cancellingRef.current) {
        const next = titleValRef.current.trim() || '新建组';
        if (next !== latestServerTitleRef.current) {
          useCanvasStore.getState().updateGroupData(id, { title: next });
        }
      }
    };
  }, [id]);

  useEffect(() => {
    if (!editing) {
      setTitleVal(data.title || '新建组');
    }
  }, [data.title, editing]);

  // Keep `hovered` true while pointer is anywhere inside the group bounds (including over sibling inner nodes)
  // or crossing the 24px gap up into the floating toolbar pill.
  // Cache rects on enter and throttle re-measurement to ~100ms instead of 2x getBoundingClientRect() per pixel.
  useEffect(() => {
    if (!hovered) return;
    let cachedBoxRect: DOMRect | null = groupBoxRef.current?.getBoundingClientRect() ?? null;
    let cachedTbRect: DOMRect | null = toolbarRef.current?.getBoundingClientRect() ?? null;
    let lastMeasuredAt = performance.now();

    const onMove = (e: PointerEvent) => {
      const target = e.target as Node | null;
      if (toolbarRef.current && target && toolbarRef.current.contains(target)) {
        return;
      }
      const box = groupBoxRef.current;
      if (!box) {
        setHovered(false);
        return;
      }
      const now = performance.now();
      if (!cachedBoxRect || (!cachedTbRect && toolbarRef.current) || now - lastMeasuredAt >= 100) {
        cachedBoxRect = box.getBoundingClientRect();
        cachedTbRect = toolbarRef.current?.getBoundingClientRect() ?? null;
        lastMeasuredAt = now;
      }
      const rect = cachedBoxRect;
      const tbRect = cachedTbRect;
      const minLeft = tbRect ? Math.min(rect.left, tbRect.left) : rect.left;
      const maxRight = tbRect ? Math.max(rect.right, tbRect.right) : rect.right;
      const minTop = tbRect ? Math.min(rect.top - 80, tbRect.top - 12) : rect.top - 80;
      const maxBottom = tbRect ? Math.max(rect.bottom, tbRect.bottom) : rect.bottom;
      const insideGroupOrToolbarZone =
        e.clientX >= minLeft - 8 &&
        e.clientX <= maxRight + 8 &&
        e.clientY >= minTop &&
        e.clientY <= maxBottom + 8;
      if (!insideGroupOrToolbarZone) {
        setHovered(false);
      }
    };
    window.addEventListener('pointermove', onMove, { passive: true });
    return () => window.removeEventListener('pointermove', onMove);
  }, [hovered]);

  useEscapeLayer(
    activePopover !== null,
    () => {
      setActivePopover(null);
    },
    LAYERS.INLINE_POPOVER,
  );

  useEffect(() => {
    if (!activePopover) return;
    const onDown = (e: PointerEvent) => {
      const target = e.target as Node | null;
      if (toolbarRef.current && target && !toolbarRef.current.contains(target)) {
        setActivePopover(null);
      }
    };
    window.addEventListener('pointerdown', onDown, true);
    return () => {
      window.removeEventListener('pointerdown', onDown, true);
    };
  }, [activePopover]);

  const colorKey = data.color && data.color in GROUP_COLOR_THEMES ? data.color : 'slate';
  const theme = GROUP_COLOR_THEMES[colorKey];

  const previewWaves = activePopover === 'run' ? collectGroupTopologicalWaves(id) : [];
  const previewInsideCount = previewWaves.reduce((acc, w) => acc + w.length, 0);

  const cancelTitleEdit = () => {
    cancellingRef.current = true;
    editingRef.current = false;
    setTitleVal(data.title || '新建组');
    setEditing(false);
  };

  useEscapeLayer(
    editing && canEditActiveCanvas,
    () => {
      cancelTitleEdit();
    },
    LAYERS.CONTEXT_PORTAL,
  );

  const commitTitle = () => {
    editingRef.current = false;
    setEditing(false);
    const next = titleValRef.current.trim() || '新建组';
    titleValRef.current = next;
    setTitleVal(next);
    if (next !== (data.title || '新建组')) {
      updateGroupData(id, { title: next });
    }
  };

  const handleConfirmRunGroup = async () => {
    const originCanvasId = useCanvasStore.getState().activeCanvasId || activeCanvasId || '';
    if (!originCanvasId || !useCanvasStore.getState().canEditActiveCanvas ||
        isGroupWaveRunning(originCanvasId, id)) return;
    const generation = getSessionGeneration();
    const epoch = getCanvasEpoch();
    const waves = collectGroupTopologicalWaves(id);
    const totalExecCount = waves.reduce((acc, w) => acc + w.length, 0);
    setActivePopover(null);
    if (totalExecCount === 0) {
      setComposerBanner({
        kind: 'error',
        text: '当前分组内没有可执行的生成节点（纯参考素材与已锁定节点已自动跳过）',
      });
      return;
    }

    const execIdSet = new Set(waves.flat().map((n) => n.id));
    const parentsByNodeId = new Map<string, string[]>();
    for (const e of useCanvasStore.getState().edges) {
      if (execIdSet.has(e.source) && execIdSet.has(e.target) && e.source !== e.target) {
        const list = parentsByNodeId.get(e.target) ?? [];
        list.push(e.source);
        parentsByNodeId.set(e.target, list);
      }
    }

    const abortCtrl = startGroupWave(originCanvasId, id);
    const cancelled = () => abortCtrl.signal.aborted || epoch !== getCanvasEpoch() ||
      generation !== getSessionGeneration() ||
      useCanvasStore.getState().activeCanvasId !== originCanvasId;
    const inputs = groupInputs(execIdSet, useCanvasStore.getState().edges);

    setComposerBanner({
      kind: 'delivered',
      agentText: `已启动「${titleVal}」拓扑分层执行（共 ${waves.length} 层 / ${totalExecCount} 个节点，同层并行）`,
    });

    const failedOrSkippedIds = new Set<string>();
    let succeededCount = 0;
    let failedCount = 0;
    let skippedCount = 0;
    let lastDoneNodeId: string | undefined;

    const writes = watchGroupWrites(inputs);
    try {
      await writes.wait();
      for (let wi = 0; wi < waves.length; wi += 1) {
        if (cancelled()) {
          break;
        }
        const wave = waves[wi];
        const waveIds = new Set(wave.map((node) => node.id));
        if (wi > 0) await writes.wait(waveIds);
        if (cancelled()) return;
        const canvas = useCanvasStore.getState();
        if (!canvas.canEditActiveCanvas) {
          setComposerBanner({ kind: 'error', text: '画布权限已变更，已停止后续生成' });
          return;
        }
        const currentInputs = groupInputs(waveIds, canvas.edges);
        const liveRuntime = useRuntimeStore.getState().nodeRuntime;
        const allNodeIds = new Set(canvas.nodes.map((node) => node.id));
        const latestNodesById = new Map(groupMembers(id).map((n) => [n.id, n]));

        const runnableNodes: LumenMediaNode[] = [];
        const runtimeBatch: Record<string, Partial<NodeRuntimeInfo>> = {};
        for (const nd of wave) {
          const fresh = latestNodesById.get(nd.id);
          if (!writes.ready(nd.id, currentInputs.get(nd.id)!, allNodeIds, canvas.hasPendingNodeMutation)) {
            failedOrSkippedIds.add(nd.id);
            failedCount++;
            continue;
          }
          if (!fresh || isNonExecutableReferenceNode(fresh) || groupNodeBusy(liveRuntime[nd.id])) {
            failedOrSkippedIds.add(nd.id);
            skippedCount += 1;
            continue;
          }
          const parents = parentsByNodeId.get(fresh.id) ?? [];
          if (parents.some((pid) => failedOrSkippedIds.has(pid))) {
            failedOrSkippedIds.add(fresh.id);
            skippedCount += 1;
            runtimeBatch[fresh.id] = {
              status: 'idle',
              progress: 0,
              lockedByAgent: false,
              message: '前置节点未完成，已跳过',
            };
            continue;
          }
          runnableNodes.push(fresh);
          runtimeBatch[fresh.id] = {
            status: 'queued',
            progress: 10,
            lockedByAgent: true,
            message: waves.length > 1 ? `第 ${wi + 1}/${waves.length} 层并行生成中...` : '生成中...',
          };
        }
        if (Object.keys(runtimeBatch).length > 0) {
          useRuntimeStore.getState().setNodeRuntimesBatch(runtimeBatch);
        }

        if (runnableNodes.length === 0) continue;

        const queued = useRuntimeStore.getState().nodeRuntime;
        const dispatchFailedIds = new Set<string>();
        await Promise.all(
          runnableNodes.map(async (nd) => {
            const cleanParams = { ...(nd.data.params ?? {}) };
            delete cleanParams.is_uploaded;
            delete cleanParams.confirm_overwrite;
            const isAudio15Node =
              nd.data.modality === 'audio' && isSeedAudio15Model(nd.data.model);
            const rawAudioTask = String(cleanParams.audio_task_type ?? '').trim().toLowerCase();
            const rawAudioPurpose = String(cleanParams.purpose ?? '').trim().toLowerCase();
            const hasDubCfg = Boolean(
              cleanParams.dubbing_config &&
                typeof cleanParams.dubbing_config === 'object' &&
                Object.keys(cleanParams.dubbing_config as Record<string, unknown>).length > 0,
            );
            const isAudio15Dubbing =
              isAudio15Node &&
              (['dubbing', 'dub', 'translate_dub'].includes(rawAudioTask) ||
                (!rawAudioTask && ['dubbing', 'dub', 'translate_dub'].includes(rawAudioPurpose)) ||
                (!rawAudioTask && !rawAudioPurpose && hasDubCfg));
            const isAudio15Separate =
              isAudio15Node &&
              (['separate', 'split', 'stem', 'stems'].includes(rawAudioTask) ||
                (!rawAudioTask && ['separate', 'split', 'stem', 'stems'].includes(rawAudioPurpose)));
            if (isAudio15Separate) {
              cleanParams.subtitles = false;
            }
            const promptToRun = isAudio15Dubbing ? '' : (nd.data.prompt || '').trim();
            try {
              await executeNodeDirect(nd.id, promptToRun, nd.data.model, cleanParams);
            } catch (err) {
              const msg = err instanceof Error ? err.message : '节点执行失败';
              dispatchFailedIds.add(nd.id);
              failedOrSkippedIds.add(nd.id);
              failedCount += 1;
              if (cancelled()) {
                return;
              }
              if (useRuntimeStore.getState().nodeRuntime[nd.id] !== queued[nd.id]) return;
              setNodeRuntime(nd.id, {
                status: 'failed',
                progress: 0,
                lockedByAgent: false,
                message: msg,
              });
              setComposerBanner({ kind: 'error', text: msg });
            }
          }),
        );

        if (cancelled()) {
          break;
        }

        const enqueuedIds = runnableNodes
          .map((nd) => nd.id)
          .filter((nid) => !dispatchFailedIds.has(nid));

        if (enqueuedIds.length > 0) {
          await waitForWaveSettlement(enqueuedIds, originCanvasId, abortCtrl.signal);
          if (cancelled()) {
            break;
          }
          const liveAfterSet = new Set(
            useCanvasStore
              .getState()
              .nodes.filter((n) => !n.hidden)
              .map((n) => n.id),
          );
          const rtAfter = useRuntimeStore.getState().nodeRuntime;
          for (const nid of enqueuedIds) {
            if (!liveAfterSet.has(nid)) {
              failedOrSkippedIds.add(nid);
              skippedCount += 1;
              continue;
            }
            const st = rtAfter[nid]?.status;
            if (st === 'done') {
              succeededCount += 1;
              lastDoneNodeId = nid;
            } else {
              failedOrSkippedIds.add(nid);
              failedCount += 1;
            }
          }
        }
      }

      if (cancelled()) {
        return;
      }

      if (succeededCount > 0 && failedCount === 0 && skippedCount === 0) {
        setComposerBanner({
          kind: 'completed',
          count: succeededCount,
          nodeId: lastDoneNodeId,
        });
      } else if (failedCount > 0) {
        setComposerBanner({
          kind: 'error',
          text: `「${titleVal}」执行结束：成功 ${succeededCount} 项，失败 ${failedCount} 项${skippedCount > 0 ? `，跳过下游 ${skippedCount} 项` : ''}`,
        });
      } else if (skippedCount > 0) {
        setComposerBanner({
          kind: 'delivered',
          agentText: `「${titleVal}」执行完成：成功 ${succeededCount} 项，跳过 ${skippedCount} 项`,
        });
      }
    } finally {
      writes.stop();
      finishGroupWave(originCanvasId, id, abortCtrl);
    }
  };

  const handleSaveAsTemplate = async () => {
    const insideMedia = collectGroupMediaNodes(id);
    if (!tplName.trim() || insideMedia.length === 0 || savingTpl) return;
    const canvasState = useCanvasStore.getState();
    const originCanvasId = canvasState.activeCanvasId || activeCanvasId || null;
    setSavingTpl(true);
    try {
      const latestGrp = canvasState.nodes.find(
        (n): n is LumenGroupNode => n.id === id && n.type === 'groupNode',
      );
      const savedGroupColor =
        latestGrp?.data.color && latestGrp.data.color in GROUP_COLOR_THEMES
          ? latestGrp.data.color
          : colorKey;

      const cleanName = tplName.trim();
      const activeCharacterCards = mergeActiveCharacterCards(
        canvasState.folderCharacterCards,
        canvasState.canvasCharacterCards,
      );
      const teamState = useTeamStore.getState();
      const isTeamScope = canvasState.activeSpaceType === 'team';
      const resolvedTeamId = teamState.activeTeamId || teamState.teams[0]?.id || null;
      const targetSpaceType: 'personal' | 'team' =
        isTeamScope && resolvedTeamId ? 'team' : 'personal';

      const { graphData, coverUrl } = serializeTemplateGraphData({
        mediaNodes: insideMedia,
        edges: canvasState.edges,
        groupTitle: cleanName,
        groupColor: savedGroupColor,
        keepTextBody: true,
        keepMediaUrls: false,
        activeCharacterCards,
        spaceType: targetSpaceType,
      });

      await createTemplateApi({
        name: cleanName,
        description: tplDesc.trim(),
        space_type: targetSpaceType,
        ...(targetSpaceType === 'team' && resolvedTeamId ? { team_id: resolvedTeamId } : {}),
        cover_url: coverUrl,
        graph_data: graphData,
      });
      useRuntimeStore.getState().bumpLibraryRefresh('templates');
      if (originCanvasId && useCanvasStore.getState().activeCanvasId !== originCanvasId) {
        return;
      }
      setActivePopover(null);
      setTplName('');
      setTplDesc('');
      setComposerBanner({
        kind: 'delivered',
        agentText: `已创建模板「${cleanName}」（已保存分组背景色），可在左侧素材库 -> 模板中随时复用`,
      });
    } catch (err) {
      if (originCanvasId && useCanvasStore.getState().activeCanvasId !== originCanvasId) {
        return;
      }
      setComposerBanner({
        kind: 'error',
        text: err instanceof Error ? err.message : '创建模板失败',
      });
    } finally {
      setSavingTpl(false);
    }
  };

  const handleUngroup = () => {
    setActivePopover(null);
    ungroupNode(id);
  };

  const handleDeleteGroupAndNodes = () => {
    setActivePopover(null);
    const memberCount = (data.memberNodeIds ?? []).length;
    if (memberCount > 0) {
      setConfirmDeleteGroupOpen(true);
    } else {
      deleteGroupWithMembers(id);
    }
  };

  const tooltipCls = (hoverSelector: string) =>
    `pointer-events-none absolute -top-8 left-1/2 -translate-x-1/2 whitespace-nowrap rounded-[6px] border border-line-strong bg-elevated px-2 py-1 text-[11px] font-medium text-fg opacity-0 shadow-lm-md transition-opacity ${
      activePopover ? 'hidden' : hoverSelector
    }`;

  const isMultiWrapped = Boolean(selected && hasOtherSelected) || nodesSelectionActive;
  const showToolbar =
    canEditActiveCanvas &&
    Boolean(hovered || selected || activePopover !== null) &&
    !dragging &&
    !userSelectionActive &&
    !isMultiWrapped &&
    !isRefPicking;

  return (
    <>
      {/* Top-Center Floating Group Toolbar (conditionally mounted with explicit isVisible) */}
      {showToolbar && (
        <NodeToolbar
          isVisible
          position={Position.Top}
          offset={32}
          style={{ zIndex: 1020 }}
          className="nodrag nopan nowheel"
        >
        <div
          ref={toolbarRef}
          onPointerEnter={() => setHovered(true)}
          onPointerDown={(e) => e.stopPropagation()}
          onClick={(e) => e.stopPropagation()}
          className="relative flex flex-col items-center"
        >
          {/* Upward Popovers: placed above the menu bar so they never cover the group */}
          {activePopover === 'color' && (
            <div className="lumen-anim-popover-up absolute bottom-full left-1/2 z-40 mb-2 flex -translate-x-1/2 items-center gap-2 rounded-[10px] border border-line-strong bg-elevated px-2.5 py-1.5 shadow-lm-md">
              {Object.entries(GROUP_COLOR_THEMES).map(([key, item]) => {
                const active = key === colorKey;
                return (
                  <button
                    key={key}
                    type="button"
                    title={item.label}
                    onClick={() => {
                      updateGroupData(id, { color: key });
                      setActivePopover(null);
                    }}
                    className={`flex h-4 w-4 shrink-0 items-center justify-center rounded-full border-[1.5px] transition-transform hover:scale-110 ${item.swatchCls} ${
                      active ? 'ring-2 ring-fg ring-offset-1 ring-offset-elevated' : ''
                    } cursor-pointer`}
                  >
                    {active && <Check className="h-2.5 w-2.5 text-fg" strokeWidth={2.2} />}
                  </button>
                );
              })}
            </div>
          )}

          {activePopover === 'run' && (
            <div className="lumen-anim-popover-up absolute bottom-full left-1/2 z-40 mb-2 w-64 -translate-x-1/2 rounded-[12px] border border-line-strong bg-elevated p-3.5 text-[12px] text-fg shadow-lm-lg">
              <div className="font-semibold text-fg">整组执行</div>
              <p className="mt-1 text-[12px] leading-relaxed text-fg-muted">
                {previewInsideCount > 0
                  ? `将按拓扑分为 ${previewWaves.length} 层运行共 ${previewInsideCount} 个节点（同层并行，纯参考素材自动跳过）。`
                  : '当前分组内暂无可执行的生成节点。'}
              </p>
              <div className="mt-3 flex justify-end gap-1.5">
                <Button variant="ghost" size="sm" onClick={() => setActivePopover(null)}>
                  取消
                </Button>
                <Button
                  variant="primary"
                  size="sm"
                  loading={runningGroup}
                  disabled={runningGroup || previewInsideCount === 0}
                  onClick={() => void handleConfirmRunGroup()}
                >
                  确认执行
                </Button>
              </div>
            </div>
          )}

          {activePopover === 'template' && (
            <div className="lumen-anim-popover-up absolute bottom-full left-1/2 z-40 mb-2 w-68 -translate-x-1/2 space-y-2.5 rounded-[12px] border border-line-strong bg-elevated p-3.5 text-[12px] text-fg shadow-lm-lg">
              <div className="font-semibold text-fg">创建工作流模板</div>
              <input
                type="text"
                autoFocus
                value={tplName}
                onChange={(e) => setTplName(e.target.value)}
                onKeyDown={(e) => {
                  if (e.nativeEvent.isComposing || e.keyCode === 229) return;
                  if (e.key === 'Enter') {
                    e.preventDefault();
                    e.stopPropagation();
                    void handleSaveAsTemplate();
                  } else if (e.key === 'Escape') {
                    e.preventDefault();
                    e.stopPropagation();
                    setActivePopover(null);
                  }
                }}
                placeholder="输入模板名称..."
                className="h-8 w-full rounded-[8px] border border-line bg-control px-2.5 text-[12px] text-fg outline-none focus:border-accent focus:bg-panel"
              />
              <textarea
                rows={2}
                value={tplDesc}
                onChange={(e) => setTplDesc(e.target.value)}
                placeholder="简要说明模板用途（可选）..."
                className="w-full resize-none rounded-[8px] border border-line bg-control p-2 text-[12px] text-fg outline-none focus:border-accent focus:bg-panel"
              />
              <div className="flex items-center justify-between gap-1.5">
                <button
                  type="button"
                  onClick={() => {
                    const seedName = tplName.trim() || titleVal || '新建组';
                    setActivePopover(null);
                    useRuntimeStore.getState().openSaveTemplateModal([id], seedName);
                  }}
                  className="text-[11px] font-medium text-fg-faint hover:text-fg cursor-pointer"
                >
                  更多选项…
                </button>
                <div className="flex items-center gap-1.5">
                  <Button variant="ghost" size="sm" onClick={() => setActivePopover(null)}>
                    取消
                  </Button>
                  <Button
                    variant="primary"
                    size="sm"
                    loading={savingTpl}
                    disabled={!tplName.trim() || savingTpl}
                    onClick={() => void handleSaveAsTemplate()}
                  >
                    创建模板
                  </Button>
                </div>
              </div>
            </div>
          )}

          {/* Main Group Action Bar */}
          <div className="lumen-anim-pill-float flex items-center gap-0.5 rounded-[10px] border border-line-strong bg-elevated/95 p-1 shadow-lm-md backdrop-blur-md">
            {/* 1. 背景色 */}
            <button
              type="button"
              onClick={() => setActivePopover((p) => (p === 'color' ? null : 'color'))}
              aria-label="背景色"
              className="group/gcolor relative flex h-7 w-7 items-center justify-center rounded-[7px] transition-colors hover:bg-control cursor-pointer"
            >
              <span className={`h-3.5 w-3.5 rounded-full border-[1.5px] ${theme.swatchCls}`} />
              <span className={tooltipCls('group-hover/gcolor:opacity-100')}>背景色</span>
            </button>

            {/* 2. 整理布局 */}
            <button
              type="button"
              onClick={() => {
                setActivePopover(null);
                arrangeGroupNodes(id);
              }}
              aria-label="整理布局"
              className="group/ggrid relative flex h-7 w-7 items-center justify-center rounded-[7px] text-fg-muted transition-colors hover:bg-control hover:text-fg cursor-pointer"
            >
              <LayoutGrid className="h-3.5 w-3.5" strokeWidth={1.75} />
              <span className={tooltipCls('group-hover/ggrid:opacity-100')}>整理布局</span>
            </button>

            <div className="mx-0.5 h-4 w-px bg-line" />

            {/* 3. 整组执行 / 停止 */}
            <button
              type="button"
              onClick={() => {
                if (runningGroup) {
                  abortGroupWave(activeCanvasId, id);
                  useRuntimeStore.getState().showToast('已停止整组执行', 'info');
                  return;
                }
                setActivePopover((p) => (p === 'run' ? null : 'run'));
              }}
              aria-label={runningGroup ? '停止整组执行' : '整组执行'}
              className="group/grun relative flex h-7 w-7 items-center justify-center rounded-[7px] text-fg-muted transition-colors hover:bg-control hover:text-fg cursor-pointer"
            >
              {runningGroup ? (
                <Loader2 className="h-3.5 w-3.5 animate-spin text-accent" />
              ) : (
                <Play className="h-3.5 w-3.5" strokeWidth={1.75} />
              )}
              <span className={tooltipCls('group-hover/grun:opacity-100')}>
                {runningGroup ? '整组执行中（点击停止）' : '整组执行'}
              </span>
            </button>

            {/* 3b. 连播成片 (when group contains >= 2 playable video nodes) */}
            {groupVideoIdsCsv && (
              <button
                type="button"
                onClick={() => {
                  setActivePopover(null);
                  openStoryboardPlayer(groupVideoIdsCsv.split(','));
                }}
                aria-label="连播成片"
                className="group/gstory relative flex h-7 items-center gap-1 rounded-full bg-cta px-2.5 text-[12px] font-medium text-cta-fg shadow-lm-cta transition-colors hover:bg-cta-hover cursor-pointer"
              >
                <Clapperboard className="h-3.5 w-3.5" strokeWidth={1.75} />
                <span>连播成片</span>
                <span className={tooltipCls('group-hover/gstory:opacity-100')}>
                  分镜连播预览与一键导出 MP4
                </span>
              </button>
            )}

            {/* 4. 创建模板 */}
            <button
              type="button"
              onClick={() => {
                setTplName(titleVal || '新建组');
                setActivePopover((p) => (p === 'template' ? null : 'template'));
              }}
              aria-label="创建模板"
              className="group/gtpl relative flex h-7 w-7 items-center justify-center rounded-[7px] text-fg-muted transition-colors hover:bg-control hover:text-fg cursor-pointer"
            >
              <Workflow className="h-3.5 w-3.5" strokeWidth={1.75} />
              <span className={tooltipCls('group-hover/gtpl:opacity-100')}>创建模板</span>
            </button>

            {/* 5. 解组 */}
            <button
              type="button"
              onClick={handleUngroup}
              aria-label="解组"
              className="group/gungroup relative flex h-7 w-7 items-center justify-center rounded-[7px] text-fg-muted transition-colors hover:bg-control hover:text-fg cursor-pointer"
            >
              <Ungroup className="h-3.5 w-3.5" strokeWidth={1.75} />
              <span className={tooltipCls('group-hover/gungroup:opacity-100')}>解组</span>
            </button>

            {/* 6. 删除（连同组与组内节点一并删除） */}
            <button
              type="button"
              onClick={handleDeleteGroupAndNodes}
              aria-label="删除"
              className="group/gdel relative flex h-7 w-7 items-center justify-center rounded-[7px] text-fg-muted transition-colors hover:bg-danger/12 hover:text-danger cursor-pointer"
            >
              <Trash2 className="h-3.5 w-3.5" strokeWidth={1.75} />
              <span className={tooltipCls('group-hover/gdel:opacity-100')}>删除</span>
            </button>
          </div>
        </div>
      </NodeToolbar>
      )}

      {/* Main Group Container */}
      <div
        ref={groupBoxRef}
        onPointerEnter={() => setHovered(true)}
        onContextMenu={(e) => {
          e.preventDefault();
          e.stopPropagation();
        }}
        className={`relative h-full w-full rounded-[12px] border-[1.5px] transition-colors ${
          selected ? theme.boxSelected : theme.boxUnselected
        } ${isHighlighted ? '!border-accent' : ''} ${
          isFlashing ? 'lumen-agent-flash' : ''
        } ${
          isRefPicking ? 'pointer-events-none opacity-40' : ''
        }`}
      >
        <NodeResizer
          isVisible={canEditActiveCanvas && !isRefPicking && Boolean(selected || hovered)}
          minWidth={320}
          minHeight={260}
          lineStyle={{ borderColor: 'transparent', borderWidth: 10 }}
          handleStyle={{ opacity: 0, width: 14, height: 14 }}
          shouldResize={(_e, params) => {
            const memberIds = data.memberNodeIds;
            if (!memberIds || memberIds.length === 0) return true;
            const byId = new Map(useCanvasStore.getState().nodes.map((n) => [n.id, n]));
            for (const mid of memberIds) {
              const mn = byId.get(mid);
              if (!mn || mn.hidden) continue;
              const { width: nw, height: nh } = nodeSize(mn);
              if (
                params.x > mn.position.x - 14 ||
                params.y > mn.position.y - 34 ||
                params.x + params.width < mn.position.x + nw + 14 ||
                params.y + params.height < mn.position.y + nh + 14
              ) {
                return false;
              }
            }
            return true;
          }}
          onResizeEnd={(_e, params) => {
            persistGroupBounds(id, params.x, params.y, params.width, params.height);
          }}
        />

        {/* External Top-Left Group Title Badge (MUST remain outside top border via bottom-full mb-1.5) */}
        <div className="nodrag absolute bottom-full left-0.5 z-10 mb-1.5 flex items-center gap-2">
          {editing && canEditActiveCanvas ? (
            <input
              type="text"
              autoFocus
              onFocus={(e) => e.currentTarget.select()}
              value={titleVal}
              onChange={(e) => {
                const v = e.target.value;
                titleValRef.current = v;
                setTitleVal(v);
              }}
              onBlur={() => {
                if (cancellingRef.current) {
                  cancellingRef.current = false;
                  return;
                }
                commitTitle();
              }}
              onKeyDown={(e) => {
                if (e.nativeEvent.isComposing || e.keyCode === 229) return;
                if (e.key === 'Enter') {
                  e.preventDefault();
                  e.stopPropagation();
                  commitTitle();
                } else if (e.key === 'Escape') {
                  e.preventDefault();
                  e.stopPropagation();
                  cancelTitleEdit();
                }
              }}
              onClick={(e) => e.stopPropagation()}
              className="w-40 rounded-[6px] border border-accent bg-panel px-1.5 py-0.5 text-[12px] font-medium text-fg outline-none"
            />
          ) : (
            <span
              onDoubleClick={(e) => {
                e.stopPropagation();
                if (!canEditActiveCanvas) return;
                cancellingRef.current = false;
                const initial = data.title || '新建组';
                titleValRef.current = initial;
                editingRef.current = true;
                setTitleVal(initial);
                setEditing(true);
              }}
              title={canEditActiveCanvas ? '双击重命名分组' : undefined}
              className={`max-w-[240px] truncate text-[12px] font-medium text-fg-muted transition-colors select-none ${
                canEditActiveCanvas ? 'hover:text-fg cursor-text' : ''
              }`}
            >
              {titleVal}
            </span>
          )}

          {groupVideoIdsCsv && (
            <button
              type="button"
              onClick={(e) => {
                e.stopPropagation();
                openStoryboardPlayer(groupVideoIdsCsv.split(','));
              }}
              title="连播预览本组视频镜头并导出粗剪 MP4"
              className="inline-flex h-5 items-center gap-1 rounded-[6px] border border-line-strong bg-elevated/95 px-2 text-[11px] font-medium text-fg-muted shadow-lm-sm transition-colors hover:text-fg cursor-pointer"
            >
              <Clapperboard className="h-3 w-3" strokeWidth={1.75} />
              <span>连播成片</span>
            </button>
          )}
        </div>
      </div>
      <ConfirmDialogModal
        open={confirmDeleteGroupOpen}
        title="删除分组及组内节点"
        description={`确定要删除分组「${titleVal || '新建组'}」及其包含的 ${(data.memberNodeIds ?? []).length} 个节点吗？（若仅需拆开分组并保留节点，请点击「解组」）`}
        onCancel={() => setConfirmDeleteGroupOpen(false)}
        onConfirm={() => {
          setConfirmDeleteGroupOpen(false);
          deleteGroupWithMembers(id);
        }}
      />
    </>
  );
}

export const GroupNode = memo(GroupNodeComponent);
