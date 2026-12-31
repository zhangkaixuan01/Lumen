import { observeNode } from '@/api/editBaselines';
import { isJsonValueEqual } from './canvasHistory';
import { tryNormalizeNodeModel } from '@/config/models/normalization';
import { abortGroupWave } from '@/lib/groupWaveManager';
import { useAudioPlaybackStore } from '@/store/useAudioPlaybackStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import type {
  ApiNodeRecord,
  LumenEdgeData,
  LumenGroupNode,
  LumenMediaNode,
  MediaNodeData,
  NodeModality,
  PinColor,
  TextCardColor,
} from '@/types/canvas';
import { MODALITY_LABELS, normalizeNodeModality } from './canvasMapping';
import { nodePatchQueue } from './canvasSession';
import { type CanvasStoreState, type CanvasActionContext } from './canvasState';
import { areStringArraysEqual } from './canvasDerived';
import { stopStaleAudioForNode } from './canvasPlayback';

type Actions = Pick<CanvasStoreState,
  | 'upsertServerNodesAndEdges'
  | 'applyServerRemovals'
>;

export function createCanvasServerActions(context: CanvasActionContext): Actions {
  const { set, get, getHistory } = context;
  return {
    upsertServerNodesAndEdges: (rawNodes, rawEdges) => {
      const temporal = getHistory();
      const wasTracking = temporal.isTracking;
      let structuralChange = false;
      if (wasTracking) temporal.pause();
      try {
        set((state) => {
          const byId = new Map<string, number>();
          state.nodes.forEach((n, idx) => byId.set(n.id, idx));

          for (const rn of rawNodes) {
            if (!rn || rn.id == null) continue;
            const id = String(rn.id);
            const cfg =
              rn.config && typeof rn.config === 'object'
                ? (rn.config as Record<string, unknown>)
                : {};

            const isGroup = Boolean(cfg.is_group);
            const existingIdx = byId.get(id);
            if (
              state.activeCanvasId &&
              (existingIdx === undefined ||
                (!state.nodes[existingIdx].dragging && !nodePatchQueue.has(id)))
            ) {
              observeNode(state.activeCanvasId, rn as Partial<ApiNodeRecord>);
            }
            const hasPosX = typeof rn.position_x === 'number';
            const hasPosY = typeof rn.position_y === 'number';
            const hasWidth = typeof rn.width === 'number';
            const hasHeight = typeof rn.height === 'number';
            const hasTitle = typeof rn.title === 'string';

            if (isGroup) {
              const hasColor = typeof cfg.group_color === 'string';
              const hasMembers = Array.isArray(cfg.member_node_ids);
              const nextMembers = hasMembers
                ? (cfg.member_node_ids as unknown[]).map(String)
                : undefined;

              if (existingIdx !== undefined) {
                const prev = state.nodes[existingIdx];
                if (prev.type === 'groupNode') {
                  const hasPendingGroupPatch = nodePatchQueue.has(id);
                  if (!prev.dragging && !hasPendingGroupPatch) {
                    const nextX = hasPosX ? Number(rn.position_x) : prev.position.x;
                    const nextY = hasPosY ? Number(rn.position_y) : prev.position.y;
                    if (nextX !== prev.position.x || nextY !== prev.position.y) {
                      prev.position = { x: nextX, y: nextY };
                    }
                  }
                  if (!hasPendingGroupPatch) {
                    const nextWidth = hasWidth ? Number(rn.width) : prev.style?.width;
                    const nextHeight = hasHeight ? Number(rn.height) : prev.style?.height;
                    if (
                      nextWidth !== prev.style?.width ||
                      nextHeight !== prev.style?.height ||
                      prev.style?.zIndex !== -1
                    ) {
                      prev.style = {
                        ...prev.style,
                        ...(hasWidth ? { width: Number(rn.width) } : {}),
                        ...(hasHeight ? { height: Number(rn.height) } : {}),
                        zIndex: -1,
                      };
                    }
                    const nextTitle = hasTitle ? String(rn.title) || '新建组' : prev.data.title;
                    const nextColor = hasColor ? String(cfg.group_color) : prev.data.color;
                    const locked = Boolean(cfg.locked);
                    const nextGroupMembers =
                      nextMembers !== undefined ? nextMembers : prev.data.memberNodeIds;
                    if (
                      nextTitle !== prev.data.title ||
                      nextColor !== prev.data.color || locked !== Boolean(prev.data.locked) ||
                      !areStringArraysEqual(prev.data.memberNodeIds, nextGroupMembers)
                    ) {
                      prev.data = {
                        ...prev.data,
                        title: nextTitle,
                        color: nextColor, locked,
                        memberNodeIds: nextGroupMembers,
                      };
                    }
                  }
                } else {
                  structuralChange = true;
                  state.nodes[existingIdx] = {
                    id,
                    type: 'groupNode',
                    position: {
                      x: hasPosX ? Number(rn.position_x) : prev.position.x,
                      y: hasPosY ? Number(rn.position_y) : prev.position.y,
                    },
                    style: {
                      width: hasWidth ? Number(rn.width) : 560,
                      height: hasHeight ? Number(rn.height) : 340,
                      zIndex: -1,
                    },
                    data: {
                      title: hasTitle && String(rn.title) ? String(rn.title) : '新建组',
                      color: hasColor ? String(cfg.group_color) : 'slate',
                      locked: Boolean(cfg.locked), memberNodeIds: nextMembers ?? [],
                    },
                  };
                }
              } else {
                structuralChange = true;
                const newGroup: LumenGroupNode = {
                  id,
                  type: 'groupNode',
                  position: {
                    x: hasPosX ? Number(rn.position_x) : 200,
                    y: hasPosY ? Number(rn.position_y) : 160,
                  },
                  style: {
                    width: hasWidth ? Number(rn.width) : 560,
                    height: hasHeight ? Number(rn.height) : 340,
                    zIndex: -1,
                  },
                  data: {
                    title: hasTitle && String(rn.title) ? String(rn.title) : '新建组',
                    color: hasColor ? String(cfg.group_color) : 'slate',
                    locked: Boolean(cfg.locked), memberNodeIds: nextMembers ?? [],
                  },
                };
                // Put new group nodes at front so they render behind media nodes
                state.nodes.unshift(newGroup);
                for (const [key, idx] of byId.entries()) {
                  byId.set(key, idx + 1);
                }
                byId.set(id, 0);
              }
              continue;
            }

            // Media node upsert (preserve existing fields on partial patches)
            const hasPins = 'pin_colors' in cfg || 'pin_color' in cfg;
            let resolvedPins: Exclude<PinColor, null>[] | undefined;
            if (hasPins) {
              const rawPins = Array.isArray(cfg.pin_colors)
                ? (cfg.pin_colors as Exclude<PinColor, null>[])
                : [];
              const legacyPin = (cfg.pin_color as PinColor | undefined) ?? null;
              resolvedPins = rawPins.length > 0 ? rawPins : legacyPin ? [legacyPin] : [];
            }

            const hasOutput =
              'output' in rn && rn.output !== undefined && rn.output !== null && typeof rn.output === 'object';
            const hasStyleObj =
              'style' in rn && rn.style !== undefined && rn.style !== null && typeof rn.style === 'object';

            if (existingIdx !== undefined) {
              const prev = state.nodes[existingIdx];
              if (prev.type === 'mediaNode') {
                const hasPendingPatch = nodePatchQueue.has(id);
                const isActivelyTyping =
                  useRuntimeStore.getState().localEditingNodeId === id;
                if (!prev.dragging && !hasPendingPatch) {
                  const nextX = hasPosX ? Number(rn.position_x) : prev.position.x;
                  const nextY = hasPosY ? Number(rn.position_y) : prev.position.y;
                  if (nextX !== prev.position.x || nextY !== prev.position.y) {
                    prev.position = { x: nextX, y: nextY };
                  }
                }
                if (hasStyleObj && !hasPendingPatch) {
                  const nextStyle = {
                    ...prev.style,
                    ...(rn.style as Record<string, unknown>),
                  };
                  if (!isJsonValueEqual(prev.style, nextStyle)) {
                    prev.style = nextStyle;
                  }
                }
                const effModality: NodeModality =
                  typeof rn.node_type === 'string'
                    ? normalizeNodeModality(rn.node_type, prev.data.modality)
                    : prev.data.modality;
                const nextTitle =
                  !hasPendingPatch && hasTitle && String(rn.title).length > 0
                    ? String(rn.title)
                    : prev.data.title;
                const nextExecMode =
                  !hasPendingPatch && typeof rn.execution_mode === 'string'
                    ? (rn.execution_mode as 'manual' | 'agent')
                    : prev.data.executionMode;
                const nextPrompt =
                  'prompt' in cfg && !hasPendingPatch && !isActivelyTyping
                    ? String(cfg.prompt ?? '')
                    : prev.data.prompt;
                const nextModel =
                  'model' in cfg && !hasPendingPatch
                    ? tryNormalizeNodeModel(effModality, cfg.model)
                    : prev.data.model;
                const incomingParams =
                  !hasPendingPatch &&
                  'params' in cfg &&
                  cfg.params &&
                  typeof cfg.params === 'object'
                    ? (cfg.params as Record<string, unknown>)
                    : undefined;
                const paramsChanged =
                  incomingParams !== undefined &&
                  !isJsonValueEqual(prev.data.params, incomingParams);
                const nextLocked =
                  !hasPendingPatch && 'locked' in cfg
                    ? Boolean(cfg.locked)
                    : prev.data.locked;
                const pinsChanged =
                  !hasPendingPatch &&
                  resolvedPins !== undefined &&
                  (!areStringArraysEqual(prev.data.pinColors, resolvedPins) ||
                    (resolvedPins[0] ?? null) !== (prev.data.pinColor ?? null));
                const nextCardColor =
                  !hasPendingPatch &&
                  'card_color' in cfg &&
                  typeof cfg.card_color === 'string'
                    ? (cfg.card_color as TextCardColor)
                    : prev.data.cardColor;
                const nextCardWidth =
                  !hasPendingPatch && rn.width === null ? undefined :
                  !hasPendingPatch && hasWidth ? Number(rn.width) : prev.data.cardWidth;
                const nextCardHeight =
                  !hasPendingPatch && rn.height === null ? undefined :
                  !hasPendingPatch && hasHeight ? Number(rn.height) : prev.data.cardHeight;
                const nextAgentName =
                  'agent_name' in cfg
                    ? (cfg.agent_name as string | undefined)
                    : prev.data.agentName;
                const nextAgentColor =
                  'agent_color' in cfg
                    ? (cfg.agent_color as string | undefined)
                    : prev.data.agentColor;
                const nextAgentRole =
                  'agent_role' in cfg
                    ? (cfg.agent_role as string | undefined)
                    : prev.data.agentRole;
                const nextCreatedAt =
                  typeof rn.created_at === 'string' && rn.created_at
                    ? rn.created_at
                    : prev.data.created_at;
                let incomingOutput = hasOutput
                  ? (rn.output as MediaNodeData['output'])
                  : undefined;
                // Preserve already-loaded full version history across trimmed bootstrap reconciles
                // when server reports identical version count, max version, and active output.
                if (
                  incomingOutput &&
                  incomingOutput.versions_trimmed &&
                  prev.data.output &&
                  !prev.data.output.versions_trimmed &&
                  Array.isArray(prev.data.output.versions) &&
                  typeof incomingOutput.versions_count === 'number' &&
                  typeof incomingOutput.versions_max_version === 'number' &&
                  prev.data.output.versions.length === incomingOutput.versions_count &&
                  (prev.data.output.active_version_id ?? null) ===
                    (incomingOutput.active_version_id ?? null) &&
                  prev.data.output.active_version === incomingOutput.active_version &&
                  prev.data.output.url === incomingOutput.url &&
                  prev.data.output.text === incomingOutput.text
                ) {
                  let prevMaxVer: number | null = null;
                  for (const v of prev.data.output.versions) {
                    if (typeof v?.version === 'number' && Number.isFinite(v.version)) {
                      prevMaxVer =
                        prevMaxVer === null ? v.version : Math.max(prevMaxVer, v.version);
                    }
                  }
                  const resolvedPrevMaxVer = prevMaxVer ?? prev.data.output.versions.length;
                  if (resolvedPrevMaxVer === incomingOutput.versions_max_version) {
                    incomingOutput = {
                      ...incomingOutput,
                      versions: prev.data.output.versions,
                      versions_trimmed: false,
                    };
                  }
                }
                const outputChanged =
                  incomingOutput !== undefined &&
                  !isJsonValueEqual(prev.data.output, incomingOutput);
                // Timeline Studio: mirror server-owned `config.timeline_spec` (only when present in patch)
                const nextTimelineSpec =
                  'timeline_spec' in cfg
                    ? cfg.timeline_spec && typeof cfg.timeline_spec === 'object'
                      ? (cfg.timeline_spec as Record<string, unknown>)
                      : null
                    : prev.data.timelineSpec;
                const timelineSpecChanged =
                  'timeline_spec' in cfg &&
                  !isJsonValueEqual(prev.data.timelineSpec ?? null, nextTimelineSpec ?? null);
                const effectiveHasUrl = Boolean(
                  (incomingOutput !== undefined ? incomingOutput?.url : prev.data.output?.url)?.trim(),
                );
                const nextLastSkipReason = effectiveHasUrl
                  ? undefined
                  : 'last_skip_reason' in cfg
                    ? typeof cfg.last_skip_reason === 'string' && cfg.last_skip_reason.trim()
                      ? cfg.last_skip_reason.trim()
                      : undefined
                    : prev.data.last_skip_reason;
                const lastSkipReasonChanged = nextLastSkipReason !== prev.data.last_skip_reason;

                const dataChanged =
                  effModality !== prev.data.modality ||
                  nextTitle !== prev.data.title ||
                  nextExecMode !== prev.data.executionMode ||
                  nextPrompt !== prev.data.prompt ||
                  nextModel !== prev.data.model ||
                  paramsChanged ||
                  nextLocked !== prev.data.locked ||
                  pinsChanged ||
                  nextCardColor !== prev.data.cardColor ||
                  nextCardWidth !== prev.data.cardWidth ||
                  nextCardHeight !== prev.data.cardHeight ||
                  nextAgentName !== prev.data.agentName ||
                  nextAgentColor !== prev.data.agentColor ||
                  nextAgentRole !== prev.data.agentRole ||
                  nextCreatedAt !== prev.data.created_at ||
                  outputChanged ||
                  timelineSpecChanged ||
                  lastSkipReasonChanged;

                if (dataChanged) {
                  prev.data = {
                    ...prev.data,
                    modality: effModality,
                    title: nextTitle,
                    executionMode: nextExecMode,
                    prompt: nextPrompt,
                    model: nextModel,
                    ...(paramsChanged ? { params: incomingParams } : {}),
                    locked: nextLocked,
                    ...(pinsChanged
                      ? { pinColors: resolvedPins, pinColor: resolvedPins![0] ?? null }
                      : {}),
                    cardColor: nextCardColor,
                    cardWidth: nextCardWidth,
                    cardHeight: nextCardHeight,
                    agentName: nextAgentName,
                    agentColor: nextAgentColor,
                    agentRole: nextAgentRole,
                    last_skip_reason: nextLastSkipReason,
                    ...(nextCreatedAt !== undefined ? { created_at: nextCreatedAt } : {}),
                    ...(outputChanged ? { output: incomingOutput } : {}),
                    ...(timelineSpecChanged ? { timelineSpec: nextTimelineSpec } : {}),
                  };
                }
                const nextDraggable = Boolean(nextLocked) ? false : undefined;
                if (prev.draggable !== nextDraggable) {
                  prev.draggable = nextDraggable;
                }
              } else {
                structuralChange = true;
                const modality = normalizeNodeModality(rn.node_type, 'text');
                const isLocked = Boolean(cfg.locked);
                state.nodes[existingIdx] = {
                  id,
                  type: 'mediaNode',
                  position: {
                    x: hasPosX ? Number(rn.position_x) : prev.position.x,
                    y: hasPosY ? Number(rn.position_y) : prev.position.y,
                  },
                  draggable: isLocked ? false : undefined,
                  ...(hasStyleObj ? { style: rn.style as Record<string, unknown> } : {}),
                  data: {
                    modality,
                    title: hasTitle && String(rn.title) ? String(rn.title) : MODALITY_LABELS[modality],
                    executionMode: (rn.execution_mode as 'manual' | 'agent') ?? 'agent',
                    prompt: String(cfg.prompt ?? ''),
                    model: tryNormalizeNodeModel(modality, cfg.model),
                    params: (cfg.params as Record<string, unknown> | undefined) ?? {},
                    pinColor: resolvedPins?.[0] ?? null,
                    pinColors: resolvedPins ?? [],
                    cardColor: (cfg.card_color as TextCardColor | undefined) ?? 'default',
                    cardWidth: hasWidth ? Number(rn.width) : undefined,
                    cardHeight: hasHeight ? Number(rn.height) : undefined,
                    locked: isLocked,
                    agentName: cfg.agent_name as string | undefined,
                    agentColor: cfg.agent_color as string | undefined,
                    agentRole: cfg.agent_role as string | undefined,
                    ...(typeof cfg.last_skip_reason === 'string' && cfg.last_skip_reason.trim()
                      ? { last_skip_reason: cfg.last_skip_reason.trim() }
                      : {}),
                    ...(typeof rn.created_at === 'string' && rn.created_at
                      ? { created_at: rn.created_at }
                      : {}),
                    ...(cfg.timeline_spec && typeof cfg.timeline_spec === 'object'
                      ? { timelineSpec: cfg.timeline_spec as Record<string, unknown> }
                      : {}),
                    output: hasOutput ? (rn.output as MediaNodeData['output']) : undefined,
                  },
                };
              }
            } else {
              structuralChange = true;
              const modality = normalizeNodeModality(rn.node_type, 'text');
              const isLocked = Boolean(cfg.locked);
              const mapped: LumenMediaNode = {
                id,
                type: 'mediaNode',
                position: {
                  x: hasPosX ? Number(rn.position_x) : 240,
                  y: hasPosY ? Number(rn.position_y) : 180,
                },
                draggable: isLocked ? false : undefined,
                ...(hasStyleObj ? { style: rn.style as Record<string, unknown> } : {}),
                data: {
                  modality,
                  title: hasTitle && String(rn.title) ? String(rn.title) : MODALITY_LABELS[modality],
                  executionMode: (rn.execution_mode as 'manual' | 'agent') ?? 'agent',
                  prompt: String(cfg.prompt ?? ''),
                  model: tryNormalizeNodeModel(modality, cfg.model),
                  params: (cfg.params as Record<string, unknown> | undefined) ?? {},
                  pinColor: resolvedPins?.[0] ?? null,
                  pinColors: resolvedPins ?? [],
                  cardColor: (cfg.card_color as TextCardColor | undefined) ?? 'default',
                  cardWidth: hasWidth ? Number(rn.width) : undefined,
                  cardHeight: hasHeight ? Number(rn.height) : undefined,
                  locked: isLocked,
                  agentName: cfg.agent_name as string | undefined,
                  agentColor: cfg.agent_color as string | undefined,
                  agentRole: cfg.agent_role as string | undefined,
                  ...(typeof cfg.last_skip_reason === 'string' && cfg.last_skip_reason.trim()
                    ? { last_skip_reason: cfg.last_skip_reason.trim() }
                    : {}),
                  ...(typeof rn.created_at === 'string' && rn.created_at
                    ? { created_at: rn.created_at }
                    : {}),
                  ...(cfg.timeline_spec && typeof cfg.timeline_spec === 'object'
                    ? { timelineSpec: cfg.timeline_spec as Record<string, unknown> }
                    : {}),
                  output: hasOutput ? (rn.output as MediaNodeData['output']) : undefined,
                },
              };
              state.nodes.push(mapped);
              byId.set(id, state.nodes.length - 1);
            }
          }

          const edgeById = new Map(state.edges.map((e, i) => [e.id, i]));
          for (const re of rawEdges) {
            if (!re || re.id == null) continue;
            const eid = String(re.id);
            const existingEdgeIdx = edgeById.get(eid);
            const hasIncomingMeta = 'edge_meta' in re && re.edge_meta !== undefined;
            const incomingMeta = hasIncomingMeta
              ? re.edge_meta && typeof re.edge_meta === 'object'
                ? { ...(re.edge_meta as Record<string, unknown>) }
                : {}
              : undefined;
            const incomingCreatedAt =
              typeof re.created_at === 'string' && re.created_at ? re.created_at : undefined;
            if (existingEdgeIdx === undefined) {
              structuralChange = true;
              state.edges.push({
                id: eid,
                type: 'scissorEdge',
                source: String(re.source_node_id),
                target: String(re.target_node_id),
                sourceHandle: (re.source_handle as string | null | undefined) ?? undefined,
                targetHandle: (re.target_handle as string | null | undefined) ?? undefined,
                animated: false,
                data: {
                  ...(incomingMeta ?? {}),
                  ...(incomingCreatedAt ? { created_at: incomingCreatedAt } : {}),
                } as LumenEdgeData,
              });
              edgeById.set(eid, state.edges.length - 1);
            } else {
              const prevEdge = state.edges[existingEdgeIdx];
              if (
                typeof re.source_node_id === 'string' &&
                prevEdge.source !== re.source_node_id
              ) {
                prevEdge.source = re.source_node_id;
                structuralChange = true;
              }
              if (
                typeof re.target_node_id === 'string' &&
                prevEdge.target !== re.target_node_id
              ) {
                prevEdge.target = re.target_node_id;
                structuralChange = true;
              }
              if ('source_handle' in re) {
                const nextSrcHandle =
                  (re.source_handle as string | null | undefined) ?? undefined;
                if (prevEdge.sourceHandle !== nextSrcHandle) {
                  prevEdge.sourceHandle = nextSrcHandle;
                }
              }
              if ('target_handle' in re) {
                const nextTgtHandle =
                  (re.target_handle as string | null | undefined) ?? undefined;
                if (prevEdge.targetHandle !== nextTgtHandle) {
                  prevEdge.targetHandle = nextTgtHandle;
                }
              }
              const resolvedCreatedAt = incomingCreatedAt ?? prevEdge.data?.created_at;
              if (re.edge_meta !== undefined) {
                const nextEdgeData = {
                  ...(incomingMeta ?? {}),
                  ...(resolvedCreatedAt ? { created_at: resolvedCreatedAt } : {}),
                } as LumenEdgeData;
                if (!isJsonValueEqual(prevEdge.data, nextEdgeData)) {
                  prevEdge.data = nextEdgeData;
                }
              } else if (incomingCreatedAt && prevEdge.data?.created_at !== incomingCreatedAt) {
                prevEdge.data = {
                  ...(prevEdge.data ?? {}),
                  created_at: incomingCreatedAt,
                } as LumenEdgeData;
              }
            }
          }
        });
        if (structuralChange) {
          temporal.clear();
        }
      } finally {
        if (wasTracking) temporal.resume();
      }
      const activeAudioId = useAudioPlaybackStore.getState().activeNodeId;
      if (
        activeAudioId &&
        rawNodes.some((rn) => rn && rn.id != null && String(rn.id) === activeAudioId)
      ) {
        const committed = get().nodes.find((n) => n.id === activeAudioId);
        stopStaleAudioForNode(
          activeAudioId,
          committed?.type === 'mediaNode' ? committed.data.output?.url : '',
        );
      }
    },

    applyServerRemovals: (nodeIds, edgeIds) => {
      if ((!nodeIds || nodeIds.length === 0) && (!edgeIds || edgeIds.length === 0)) return;
      const canvasId = get().activeCanvasId;
      const temporal = getHistory();
      const wasTracking = temporal.isTracking;
      let removedAny = false;
      const removedGroupIds: string[] = [];
      if (wasTracking) temporal.pause();
      try {
        set((state) => {
          const nodeIdSet = new Set(nodeIds);
          const edgeIdSet = new Set(edgeIds);
          if (nodeIdSet.size > 0) {
            for (const nd of state.nodes) {
              if (nd.type === 'groupNode' && nodeIdSet.has(nd.id)) {
                removedGroupIds.push(nd.id);
              }
            }
            const prevLen = state.nodes.length;
            state.nodes = state.nodes.filter((n) => !nodeIdSet.has(n.id));
            if (state.nodes.length !== prevLen) removedAny = true;
            for (const nd of state.nodes) {
              if (nd.type === 'groupNode' && nd.data.memberNodeIds?.length) {
                nd.data.memberNodeIds = nd.data.memberNodeIds.filter(
                  (mid) => !nodeIdSet.has(mid),
                );
              }
            }
          }
          if (nodeIdSet.size > 0 || edgeIdSet.size > 0) {
            const prevEdgeLen = state.edges.length;
            state.edges = state.edges.filter(
              (e) =>
                !edgeIdSet.has(e.id) &&
                !nodeIdSet.has(e.source) &&
                !nodeIdSet.has(e.target),
            );
            if (state.edges.length !== prevEdgeLen) removedAny = true;
          }
        });
        if (removedAny) {
          temporal.clear();
        }
      } finally {
        if (wasTracking) temporal.resume();
      }
      for (const gid of removedGroupIds) {
        abortGroupWave(canvasId, gid);
      }
      if (nodeIds && nodeIds.length > 0) {
        useRuntimeStore.getState().pruneDeletedNodes(nodeIds);
        const audioStore = useAudioPlaybackStore.getState();
        for (const nid of nodeIds) {
          audioStore.stopIfNode(nid);
        }
      }
    },
  };
}
