import { stripEdgeMetaForApi } from '@/lib/edgeMetadata';
import { finishGraphDrag, mediaEdit } from './canvasHistory';
import {
  createCanvasEdgeApi,
  deleteCanvasEdgeApi,
  updateCanvasEdgeApi,
} from '@/lib/api';
import {
  type ConnectionValidationResult,
  type EdgeSlotKind,
  validateCanvasConnection,
} from '@/lib/connectionValidator';
import { nodeSize } from '@/lib/flowGeometry';
import { addEdge, applyEdgeChanges, applyNodeChanges } from '@/lib/xyflowChanges';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import type { LumenEdge, LumenEdgeData, LumenGroupNode, LumenNode } from '@/types/canvas';
import { makeId, edgeExpected } from './canvasMapping';
import { canvasModuleBag, getCanvasSessionGeneration } from './canvasSession';
import { type CanvasStoreState, type CanvasActionContext } from './canvasState';

type Actions = Pick<CanvasStoreState,
  | 'onNodesChange'
  | 'onEdgesChange'
  | 'onConnect'
  | 'reconnectEdge'
  | 'updateEdgeSlot'
>;

export function createCanvasConnectionActions(context: CanvasActionContext): Actions {
  const {
    set,
    get,
    getHistory,
    runWithoutTemporalHistory,
    enqueueNodeMutation,
    enqueueBatchNodeMutation,
  } = context;
  // Connecting, reconnecting and swapping frame slots can change model capabilities.
  // Persist only the changes produced by this connection, without echoing other node fields.
  function connectionChanges(before: LumenNode[], edges: LumenEdge[]) {
    return (targets: string[], slots: { id: string; meta: Record<string, unknown> }[]) => {
      const node_changes = [...new Set(targets)].flatMap((id) => {
        const prior = before.find((node) => node.id === id);
        const next = get().nodes.find((node) => node.id === id);
        if (prior?.type !== 'mediaNode' || next?.type !== 'mediaNode') return [];
        const patch = {
          ...(prior.data.model !== next.data.model ? { model: next.data.model } : {}),
          ...(prior.data.params !== next.data.params ? { params: next.data.params } : {}),
        };
        const edit = mediaEdit(next.data, prior.data, patch);
        if (!edit.config || !edit.expected?.config) return [];
        return [
          { id, config: edit.config, expected: edit.expected.config as Record<string, unknown> },
        ];
      });
      const slot_changes = slots.map(({ id, meta }) => {
        const prior = edges.find((e) => e.id === id);
        return {
          id,
          slot: String(meta.slot),
          expected_slot: prior?.data?.slot ?? null,
          ...(prior ? { expected: edgeExpected(prior) } : {}),
        };
      });
      return {
        ...(node_changes.length ? { node_changes } : {}),
        ...(slot_changes.length ? { slot_changes } : {}),
      };
    };
  }

  return {
    // Fast-path: pass plain partial object to bypass Immer Proxy traversal on 60-120Hz drag frames
    onNodesChange: (changes) => {
      if (changes.length === 0) return;
      const curNodes = get().nodes;
      const canEdit = get().canEditActiveCanvas;
      const hasGuardedChange =
        !canEdit ||
        changes.some((ch) => ch.type === 'remove' || ch.type === 'position');
      const rtMap = hasGuardedChange ? useRuntimeStore.getState().nodeRuntime : {};
      // A single-card drag needs only one lookup. Materialize an index for
      // multi-node changes and groups, where member lock checks need random access.
      const first = changes[0];
      const single = canEdit && changes.length === 1 && first.type === 'position'
        ? curNodes.find(n => n.id === first.id)
        : undefined;
      const curNodeById = new Map<string, LumenNode>();
      if (single?.type === 'mediaNode') {
        curNodeById.set(single.id, single);
      } else if (hasGuardedChange && canEdit) {
        for (const n of curNodes) curNodeById.set(n.id, n);
      }
      const safeChanges = hasGuardedChange
        ? changes.filter((ch) => {
            if (!canEdit && (ch.type === 'remove' || ch.type === 'position')) {
              return false;
            }
            if (ch.type === 'remove') {
              const target = curNodeById.get(ch.id);
              if (
                (target && 'locked' in target.data && target.data.locked) ||
                Boolean(rtMap[ch.id]?.lockedByAgent)
              ) {
                return false;
              }
            } else if (ch.type === 'position') {
              const target = curNodeById.get(ch.id);
              if (
                target &&
                target.type === 'mediaNode' &&
                (target.data.locked || Boolean(rtMap[ch.id]?.lockedByAgent))
              ) {
                return false;
              }
              if (
                target &&
                target.type === 'groupNode' &&
                (target.data.memberNodeIds ?? []).some((mid) => {
                  const mn = curNodeById.get(mid);
                  return Boolean(
                    mn &&
                      mn.type === 'mediaNode' &&
                      (mn.data.locked || Boolean(rtMap[mid]?.lockedByAgent)),
                  );
                })
              ) {
                return false;
              }
            }
            return true;
          })
        : changes;

      if (safeChanges.length === 0) return;

      let nextNodes = applyNodeChanges(safeChanges, curNodes);

      // During marquee or multi-select, keep a non-empty groupNode selected ONLY when all its visible members are selected
      const hasSelectChange = safeChanges.some((ch) => ch.type === 'select');
      if (hasSelectChange) {
        const selectedContentIds = new Set<string>();
        const visibleContentIds = new Set<string>();
        for (const nd of nextNodes) {
          if (!nd.hidden && nd.type !== 'groupNode') {
            visibleContentIds.add(nd.id);
            if (nd.selected) selectedContentIds.add(nd.id);
          }
        }
        if (selectedContentIds.size > 0) {
          let needsGroupDeselect = false;
          for (const nd of nextNodes) {
            if (nd.type === 'groupNode' && nd.selected) {
              const visMembers = (nd.data.memberNodeIds ?? []).filter((mid) =>
                visibleContentIds.has(mid),
              );
              if (
                visMembers.length > 0 &&
                !visMembers.every((mid) => selectedContentIds.has(mid))
              ) {
                needsGroupDeselect = true;
                break;
              }
            }
          }
          if (needsGroupDeselect) {
            nextNodes = nextNodes.map((nd) => {
              if (nd.type === 'groupNode' && nd.selected) {
                const visMembers = (nd.data.memberNodeIds ?? []).filter((mid) =>
                  visibleContentIds.has(mid),
                );
                if (
                  visMembers.length > 0 &&
                  !visMembers.every((mid) => selectedContentIds.has(mid))
                ) {
                  return { ...nd, selected: false };
                }
              }
              return nd;
            });
          }
        }
      }

      const hasPositionChange = safeChanges.some((ch) => ch.type === 'position');
      const hasDimensionsChange = safeChanges.some((ch) => ch.type === 'dimensions');

      if (hasPositionChange || hasDimensionsChange) {
        const movedIdsInChanges = new Set<string>();
        const resizingIds = new Set<string>();
        for (const ch of safeChanges) {
          if (ch.type === 'position' && ch.position) {
            movedIdsInChanges.add(ch.id);
          } else if (ch.type === 'dimensions') {
            resizingIds.add(ch.id);
          }
        }

        const deltaByMember = new Map<string, { dx: number; dy: number }>();
        // 1. When a groupNode is dragged (not resized), translate all its member nodes together
        if (hasPositionChange && movedIdsInChanges.size > 0) {
          const lookupCur = curNodeById;
          for (const ch of safeChanges) {
            if (ch.type === 'position' && ch.position && !resizingIds.has(ch.id)) {
              const prevGrp = lookupCur.get(ch.id);
              if (prevGrp && prevGrp.type === 'groupNode') {
                const dx = ch.position.x - prevGrp.position.x;
                const dy = ch.position.y - prevGrp.position.y;
                if (dx !== 0 || dy !== 0) {
                  for (const mid of prevGrp.data.memberNodeIds ?? []) {
                    if (!movedIdsInChanges.has(mid)) {
                      const mn = lookupCur.get(mid);
                      if (
                        mn &&
                        mn.type === 'mediaNode' &&
                        (mn.data.locked || Boolean(rtMap[mid]?.lockedByAgent))
                      ) {
                        continue;
                      }
                      deltaByMember.set(mid, { dx, dy });
                    }
                  }
                }
              }
            }
          }
          if (deltaByMember.size > 0) {
            nextNodes = nextNodes.map((n) => {
              const delta = deltaByMember.get(n.id);
              return delta
                ? { ...n, position: { x: n.position.x + delta.dx, y: n.position.y + delta.dy } }
                : n;
            });
          }
        }

        // 2. Build the membership index only when at least one group needs clamping.
        if (movedIdsInChanges.size > 0 || resizingIds.size > 0 || deltaByMember.size > 0) {
          const affectedIds = new Set<string>(movedIdsInChanges);
          for (const id of resizingIds) affectedIds.add(id);
          for (const id of deltaByMember.keys()) affectedIds.add(id);

          const affectedGroups: LumenGroupNode[] = [];
          for (let i = 0; i < nextNodes.length; i += 1) {
            const nd = nextNodes[i];
            if (nd.type === 'groupNode') {
              const memberIds = nd.data.memberNodeIds;
              if (!memberIds || memberIds.length === 0) continue;
              if (
                affectedIds.has(nd.id) ||
                memberIds.some((mid) => affectedIds.has(mid))
              ) {
                affectedGroups.push(nd);
              }
            }
          }

          if (affectedGroups.length > 0) {
            const nextNodeById = new Map<string, LumenNode>();
            for (const nd of nextNodes) nextNodeById.set(nd.id, nd);
            const PAD_X = 16;
            const PAD_TOP = 36;
            const PAD_BOTTOM = 16;
            const clampedPositions = new Map<string, { x: number; y: number }>();
            const grownGroups = new Map<string, { width: number; height: number }>();

            for (const grp of affectedGroups) {
              const memberIds = grp.data.memberNodeIds;
              if (!memberIds || memberIds.length === 0) continue;
              let gw = Number(grp.measured?.width ?? grp.style?.width ?? 560);
              let gh = Number(grp.measured?.height ?? grp.style?.height ?? 340);

              for (const mid of memberIds) {
                const mn = nextNodeById.get(mid);
                if (!mn || mn.hidden) continue;
                const { width: nw, height: nh } = nodeSize(mn);

                if (nw + PAD_X * 2 > gw || nh + PAD_TOP + PAD_BOTTOM > gh) {
                  gw = Math.max(gw, nw + PAD_X * 2);
                  gh = Math.max(gh, nh + PAD_TOP + PAD_BOTTOM);
                  grownGroups.set(grp.id, { width: gw, height: gh });
                }

                const minX = grp.position.x + PAD_X;
                const maxX = Math.max(minX, grp.position.x + gw - nw - PAD_X);
                const minY = grp.position.y + PAD_TOP;
                const maxY = Math.max(minY, grp.position.y + gh - nh - PAD_BOTTOM);

                const cx = Math.min(maxX, Math.max(minX, mn.position.x));
                const cy = Math.min(maxY, Math.max(minY, mn.position.y));
                if (cx !== mn.position.x || cy !== mn.position.y) {
                  if (
                    mn.type === 'mediaNode' &&
                    (mn.data.locked || Boolean(rtMap[mn.id]?.lockedByAgent))
                  ) {
                    continue;
                  }
                  clampedPositions.set(mn.id, { x: cx, y: cy });
                }
              }
            }

            if (clampedPositions.size > 0 || grownGroups.size > 0) {
              nextNodes = nextNodes.map((n) => {
                const clamped = clampedPositions.get(n.id);
                if (clamped) return { ...n, position: clamped };
                const grown = grownGroups.get(n.id);
                if (grown) {
                  return {
                    ...n,
                    style: { ...n.style, width: grown.width, height: grown.height },
                  };
                }
                return n;
              });
            }
          }
        }
      }

      const isNonHistoryChange = safeChanges.every(
        (ch) => ch.type === 'dimensions' || ch.type === 'select',
      );
      const isPureGeometryChange = safeChanges.every(
        (ch) => ch.type === 'position' || ch.type === 'dimensions',
      );
      const commitNodes = () => {
        if (isPureGeometryChange) {
          canvasModuleBag.suppressGraphMetaBump = true;
          try {
            set({ nodes: nextNodes });
          } finally {
            canvasModuleBag.suppressGraphMetaBump = false;
          }
        } else {
          set({ nodes: nextNodes });
        }
      };
      if (isNonHistoryChange) {
        runWithoutTemporalHistory(commitNodes);
      } else {
        commitNodes();
        if (hasPositionChange && curNodes.some((node) => node.dragging) &&
            !nextNodes.some((node) => node.dragging)) {
          finishGraphDrag(getHistory().pastStates.at(-1), nextNodes);
        }
      }
    },

    onEdgesChange: (changes) => {
      if (changes.length === 0) return;
      const canEdit = get().canEditActiveCanvas;
      const safeChanges = canEdit ? changes : changes.filter((ch) => ch.type !== 'remove');
      if (safeChanges.length === 0) return;
      const isNonHistoryChange = safeChanges.every((ch) => ch.type === 'select');
      if (isNonHistoryChange) {
        runWithoutTemporalHistory(() => {
          set({ edges: applyEdgeChanges(safeChanges, get().edges) });
        });
      } else {
        set({ edges: applyEdgeChanges(safeChanges, get().edges) });
      }
    },

    onConnect: (connection, edgeMeta) => {
      if (!get().canEditActiveCanvas) return false;
      if (!connection.source || !connection.target) {
        return false;
      }
      const srcId = connection.source;
      const tgtId = connection.target;
      const requestedSlot =
        typeof edgeMeta?.slot === 'string' && edgeMeta.slot
          ? (edgeMeta.slot as EdgeSlotKind)
          : undefined;
      const check: ConnectionValidationResult = validateCanvasConnection({
        sourceId: srcId,
        targetId: tgtId,
        nodes: get().nodes,
        edges: get().edges,
        requestedSlot,
        nodeRuntimeById: useRuntimeStore.getState().nodeRuntime,
      });
      if (!check.ok) {
        useRuntimeStore
          .getState()
          .showToast(check.reason || '当前两节点不支持直接连接', 'warning');
        return false;
      }

      const changes = connectionChanges(get().nodes, get().edges);

      const edgeId = makeId('edg');
      const createdAtIso = new Date().toISOString();
      const nextMeta = stripEdgeMetaForApi(edgeMeta);
      if (check.resolvedSlot) {
        nextMeta.slot = check.resolvedSlot;
      } else {
        delete nextMeta.slot;
      }

      const reSlotSet = new Set(check.reSlotEdgeIdsToReference ?? []);
      const reSlotVidSet = new Set(check.reSlotEdgeIdsToVideoRef ?? []);
      const reSlottedEdgesPayload: { id: string; meta: Record<string, unknown> }[] = [];
      let targetNodeMutated = false;

      set((state) => {
        if (reSlotSet.size > 0 || reSlotVidSet.size > 0) {
          for (const ed of state.edges) {
            if (reSlotSet.has(ed.id) || reSlotVidSet.has(ed.id)) {
              const nextSl: EdgeSlotKind = reSlotVidSet.has(ed.id) ? 'video_ref' : 'reference';
              const updatedData: LumenEdgeData = { ...(ed.data ?? {}), slot: nextSl };
              ed.data = updatedData;
              reSlottedEdgesPayload.push({
                id: ed.id,
                meta: stripEdgeMetaForApi(updatedData),
              });
            }
          }
        }
        if (
          check.targetModelPatch ||
          (check.targetParamsPatch && Object.keys(check.targetParamsPatch).length > 0)
        ) {
          const targetNd = state.nodes.find((n) => n.id === tgtId);
          if (targetNd && targetNd.type === 'mediaNode') {
            if (check.targetModelPatch) {
              targetNd.data.model = check.targetModelPatch;
              targetNodeMutated = true;
            }
            if (check.targetParamsPatch) {
              const nextParams: Record<string, unknown> = {
                ...(targetNd.data.params ?? {}),
              };
              for (const [pk, pv] of Object.entries(check.targetParamsPatch)) {
                if (pv === null || pv === undefined) {
                  if (pk in nextParams) {
                    delete nextParams[pk];
                    targetNodeMutated = true;
                  }
                } else if (nextParams[pk] !== pv) {
                  nextParams[pk] = pv;
                  targetNodeMutated = true;
                }
              }
              targetNd.data.params = nextParams;
            }
          }
        }
        state.edges = addEdge(
          {
            ...connection,
            source: srcId,
            target: tgtId,
            id: edgeId,
            type: 'scissorEdge',
            animated: false,
            data: { ...nextMeta, created_at: createdAtIso } as LumenEdgeData,
          },
          state.edges,
        );
      });

      if (check.adaptationNotice) {
        useRuntimeStore.getState().showToast(check.adaptationNotice, 'info');
      }

      const canvasId = get().activeCanvasId;
      if (canvasId) {
        const related = changes(targetNodeMutated ? [tgtId] : [], reSlottedEdgesPayload);
        void enqueueBatchNodeMutation([srcId, tgtId], async () => {
          const generation = getCanvasSessionGeneration();
          const createdEdge = await createCanvasEdgeApi(canvasId, {
            ...related,
            id: edgeId,
            source_node_id: srcId,
            target_node_id: tgtId,
            source_handle: connection.sourceHandle ?? null,
            target_handle: connection.targetHandle ?? null,
            ...(Object.keys(nextMeta).length > 0 ? { edge_meta: nextMeta } : {}),
          });
          if (createdEdge && (createdEdge.id !== edgeId || createdEdge.created_at)) {
            if (generation !== getCanvasSessionGeneration() || get().activeCanvasId !== canvasId) return;
            let edgeFound = false;
            runWithoutTemporalHistory(() => {
              set((state) => {
                if (state.activeCanvasId !== canvasId) return;
                const idx = state.edges.findIndex((e) => e.id === edgeId);
                if (idx >= 0) {
                  edgeFound = true;
                  if (createdEdge.id && createdEdge.id !== edgeId) {
                    state.edges[idx].id = createdEdge.id;
                  }
                  if (createdEdge.created_at) {
                    state.edges[idx].data = {
                      ...(state.edges[idx].data ?? {}),
                      created_at: createdEdge.created_at,
                    };
                  }
                }
              });
            });
            if (
              !edgeFound &&
              get().activeCanvasId === canvasId &&
              createdEdge.id &&
              createdEdge.id !== edgeId
            ) {
              deleteCanvasEdgeApi(canvasId, createdEdge.id).catch(() => {});
            }
          }
        });
      }
      return true;
    },

    reconnectEdge: (oldEdge, newConnection) => {
      if (!get().canEditActiveCanvas) return false;
      const newSrcId = newConnection.source;
      const newTgtId = newConnection.target;
      if (!newSrcId || !newTgtId) return false;
      const endpointSame = newSrcId === oldEdge.source && newTgtId === oldEdge.target;
      const handleSame =
        (newConnection.sourceHandle ?? null) === (oldEdge.sourceHandle ?? null) &&
        (newConnection.targetHandle ?? null) === (oldEdge.targetHandle ?? null);
      if (endpointSame && handleSame) {
        return true;
      }

      const changes = connectionChanges(get().nodes, get().edges);

      if (endpointSame) {
        set((state) => {
          const idx = state.edges.findIndex((e) => e.id === oldEdge.id);
          if (idx >= 0) {
            state.edges[idx] = {
              ...state.edges[idx],
              sourceHandle: newConnection.sourceHandle ?? undefined,
              targetHandle: newConnection.targetHandle ?? undefined,
            };
          }
        });
        const canvasId = get().activeCanvasId;
        if (canvasId) {
          void enqueueNodeMutation(oldEdge.target, () =>
            updateCanvasEdgeApi(canvasId, oldEdge.id, {
              expected: edgeExpected(oldEdge),
              source_handle: newConnection.sourceHandle ?? null,
              target_handle: newConnection.targetHandle ?? null,
            }),
          );
        }
        return true;
      }

      const check = validateCanvasConnection({
        sourceId: newSrcId,
        targetId: newTgtId,
        nodes: get().nodes,
        edges: get().edges,
        excludeEdgeId: oldEdge.id,
        nodeRuntimeById: useRuntimeStore.getState().nodeRuntime,
      });
      if (!check.ok) {
        useRuntimeStore
          .getState()
          .showToast(check.reason || '无法将连线重连到该节点', 'warning');
        return false;
      }

      const newEdgeId = oldEdge.id;
      const createdAtIso = oldEdge.data?.created_at;
      const prevSlot = oldEdge.data?.slot;
      const nextMeta = stripEdgeMetaForApi(oldEdge.data);
      if (check.resolvedSlot) {
        nextMeta.slot = check.resolvedSlot;
      } else {
        delete nextMeta.slot;
      }
      const reSlotSet = new Set(check.reSlotEdgeIdsToReference ?? []);
      const reSlotVidSet = new Set(check.reSlotEdgeIdsToVideoRef ?? []);
      const reSlottedEdgesPayload: { id: string; meta: Record<string, unknown> }[] = [];
      let oldTargetMutated = false;
      let newTargetMutated = false;

      set((state) => {
        if (
          (oldEdge.target !== newTgtId ||
            oldEdge.source !== newSrcId ||
            prevSlot !== check.resolvedSlot) &&
          (prevSlot === 'first_frame' || prevSlot === 'last_frame')
        ) {
          const oldSrcNd = state.nodes.find((n) => n.id === oldEdge.source);
          const oldTgtNd = state.nodes.find((n) => n.id === oldEdge.target);
          if (
            oldTgtNd &&
            oldTgtNd.type === 'mediaNode' &&
            oldTgtNd.data.modality === 'video' &&
            !oldTgtNd.data.locked
          ) {
            const pKey = prevSlot === 'first_frame' ? 'first_frame_url' : 'last_frame_url';
            const curUrl = oldTgtNd.data.params?.[pKey];
            const srcOut =
              oldSrcNd && oldSrcNd.type === 'mediaNode' ? oldSrcNd.data.output : undefined;
            const candUrls = new Set(
              [srcOut?.url, srcOut?.last_frame_url, srcOut?.thumbnail_url].filter(Boolean),
            );
            if (typeof curUrl === 'string' && (!candUrls.size || candUrls.has(curUrl))) {
              const cleaned = { ...(oldTgtNd.data.params ?? {}) };
              delete cleaned[pKey];
              oldTgtNd.data.params = cleaned;
              if (oldEdge.target === newTgtId) {
                newTargetMutated = true;
              } else {
                oldTargetMutated = true;
              }
            }
          }
        }

        if (reSlotSet.size > 0 || reSlotVidSet.size > 0) {
          for (const ed of state.edges) {
            if (reSlotSet.has(ed.id) || reSlotVidSet.has(ed.id)) {
              const nextSl: EdgeSlotKind = reSlotVidSet.has(ed.id) ? 'video_ref' : 'reference';
              const updatedData: LumenEdgeData = { ...(ed.data ?? {}), slot: nextSl };
              ed.data = updatedData;
              reSlottedEdgesPayload.push({
                id: ed.id,
                meta: stripEdgeMetaForApi(updatedData),
              });
            }
          }
        }

        if (
          check.targetModelPatch ||
          (check.targetParamsPatch && Object.keys(check.targetParamsPatch).length > 0)
        ) {
          const targetNd = state.nodes.find((n) => n.id === newTgtId);
          if (targetNd && targetNd.type === 'mediaNode') {
            if (check.targetModelPatch) {
              targetNd.data.model = check.targetModelPatch;
              newTargetMutated = true;
            }
            if (check.targetParamsPatch) {
              const nextParams: Record<string, unknown> = {
                ...(targetNd.data.params ?? {}),
              };
              for (const [pk, pv] of Object.entries(check.targetParamsPatch)) {
                if (pv === null || pv === undefined) {
                  if (pk in nextParams) {
                    delete nextParams[pk];
                    newTargetMutated = true;
                  }
                } else if (nextParams[pk] !== pv) {
                  nextParams[pk] = pv;
                  newTargetMutated = true;
                }
              }
              targetNd.data.params = nextParams;
            }
          }
        }

        const idx = state.edges.findIndex((e) => e.id === oldEdge.id);
        if (idx >= 0) {
          state.edges[idx] = {
            id: newEdgeId,
            type: 'scissorEdge',
            animated: false,
            source: newSrcId,
            target: newTgtId,
            sourceHandle: newConnection.sourceHandle ?? undefined,
            targetHandle: newConnection.targetHandle ?? undefined,
            data: { ...nextMeta, created_at: createdAtIso } as LumenEdgeData,
          };
        }
      });

      if (check.adaptationNotice) {
        useRuntimeStore.getState().showToast(check.adaptationNotice, 'info');
      }

      const canvasId = get().activeCanvasId;
      if (canvasId) {
        const related = changes(
          [
            ...(oldTargetMutated ? [oldEdge.target] : []),
            ...(newTargetMutated ? [newTgtId] : []),
          ],
          reSlottedEdgesPayload,
        );
        void enqueueBatchNodeMutation([oldEdge.target, newSrcId, newTgtId], () =>
          updateCanvasEdgeApi(canvasId, oldEdge.id, {
            ...related,
            expected: edgeExpected(oldEdge),
            source_node_id: newSrcId,
            target_node_id: newTgtId,
            source_handle: newConnection.sourceHandle ?? null,
            target_handle: newConnection.targetHandle ?? null,
            edge_meta: { slot: nextMeta.slot ?? null },
          }),
        );
      }
      return true;
    },

    updateEdgeSlot: (edgeId, nextSlot) => {
      if (!get().canEditActiveCanvas) return false;
      const curEdges = get().edges;
      const edge = curEdges.find((e) => e.id === edgeId);
      if (!edge) return false;
      const prevSlot = edge.data?.slot;
      if (prevSlot === nextSlot) return true;

      const changes = connectionChanges(get().nodes, get().edges);

      // One-click swap when switching `first_frame <-> last_frame` and a sibling edge holds `nextSlot`
      if (
        (nextSlot === 'first_frame' || nextSlot === 'last_frame') &&
        (prevSlot === 'first_frame' || prevSlot === 'last_frame')
      ) {
        const otherEdge = curEdges.find(
          (e) => e.id !== edgeId && e.target === edge.target && e.data?.slot === nextSlot,
        );
        if (otherEdge) {
          const tgtNode = get().nodes.find((n) => n.id === edge.target);
          const rtStatus = useRuntimeStore.getState().nodeRuntime[edge.target]?.status;
          if (
            tgtNode &&
            tgtNode.type === 'mediaNode' &&
            (tgtNode.data.locked || rtStatus === 'generating')
          ) {
            useRuntimeStore
              .getState()
              .showToast('目标视频节点已锁定或正在生成中，无法互换首尾帧', 'warning');
            return false;
          }
          let e1Meta: Record<string, unknown> = {};
          let e2Meta: Record<string, unknown> = {};
          set((state) => {
            const e1 = state.edges.find((e) => e.id === edgeId);
            const e2 = state.edges.find((e) => e.id === otherEdge.id);
            if (e1 && e2) {
              e1.data = { ...(e1.data ?? {}), slot: nextSlot };
              e2.data = { ...(e2.data ?? {}), slot: prevSlot };
              e1Meta = stripEdgeMetaForApi(e1.data);
              e2Meta = stripEdgeMetaForApi(e2.data);
            }
            const tNd = state.nodes.find((n) => n.id === edge.target);
            if (tNd && tNd.type === 'mediaNode' && tNd.data.modality === 'video') {
              const nextP: Record<string, unknown> = {
                ...(tNd.data.params ?? {}),
                video_mode: 'first_last',
              };
              delete nextP.omni_reference_task_type;
              for (const [srcNodeId, sl] of [
                [edge.source, nextSlot],
                [otherEdge.source, prevSlot],
              ] as const) {
                const sNd = state.nodes.find((n) => n.id === srcNodeId);
                const sUrl =
                  sNd && sNd.type === 'mediaNode'
                    ? sNd.data.output?.url || sNd.data.output?.thumbnail_url || ''
                    : '';
                const pKey = sl === 'first_frame' ? 'first_frame_url' : 'last_frame_url';
                if (sUrl) nextP[pKey] = sUrl;
                else delete nextP[pKey];
              }
              tNd.data.params = nextP;
            }
          });
          const canvasId = get().activeCanvasId;
          if (canvasId) {
            const related = changes([edge.target], [{ id: otherEdge.id, meta: e2Meta }]);
            void enqueueNodeMutation(edge.target, () =>
              updateCanvasEdgeApi(canvasId, edgeId, {
                ...related,
                expected: edgeExpected(edge),
                edge_meta: { slot: e1Meta.slot },
              }),
            );
          }
          useRuntimeStore.getState().showToast('已互换首帧与尾帧', 'info');
          return true;
        }
      }

      const check = validateCanvasConnection({
        sourceId: edge.source,
        targetId: edge.target,
        nodes: get().nodes,
        edges: curEdges,
        requestedSlot: nextSlot,
        excludeEdgeId: edgeId,
        nodeRuntimeById: useRuntimeStore.getState().nodeRuntime,
      });
      if (!check.ok) {
        useRuntimeStore
          .getState()
          .showToast(check.reason || '无法切换该连线槽位', 'warning');
        return false;
      }

      const resolvedSlot = check.resolvedSlot ?? nextSlot;
      const reSlotSet = new Set(check.reSlotEdgeIdsToReference ?? []);
      const reSlotVidSet = new Set(check.reSlotEdgeIdsToVideoRef ?? []);
      const reSlottedEdgesPayload: { id: string; meta: Record<string, unknown> }[] = [];
      let persistedMeta: Record<string, unknown> = {};
      let targetNodeMutated = false;

      set((state) => {
        if (reSlotSet.size > 0 || reSlotVidSet.size > 0) {
          for (const ed of state.edges) {
            if (reSlotSet.has(ed.id) || reSlotVidSet.has(ed.id)) {
              const nextSl: EdgeSlotKind = reSlotVidSet.has(ed.id) ? 'video_ref' : 'reference';
              const updatedData: LumenEdgeData = { ...(ed.data ?? {}), slot: nextSl };
              ed.data = updatedData;
              reSlottedEdgesPayload.push({
                id: ed.id,
                meta: stripEdgeMetaForApi(updatedData),
              });
            }
          }
        }
        const targetEdge = state.edges.find((e) => e.id === edgeId);
        if (targetEdge) {
          const merged = { ...(targetEdge.data ?? {}), slot: resolvedSlot };
          targetEdge.data = merged;
          persistedMeta = stripEdgeMetaForApi(merged);
        }
        if (
          check.targetModelPatch ||
          (check.targetParamsPatch && Object.keys(check.targetParamsPatch).length > 0)
        ) {
          const tNd = state.nodes.find((n) => n.id === edge.target);
          if (tNd && tNd.type === 'mediaNode') {
            if (check.targetModelPatch) {
              tNd.data.model = check.targetModelPatch;
              targetNodeMutated = true;
            }
            if (check.targetParamsPatch) {
              const nextParams: Record<string, unknown> = {
                ...(tNd.data.params ?? {}),
              };
              for (const [pk, pv] of Object.entries(check.targetParamsPatch)) {
                if (pv === null || pv === undefined) {
                  if (pk in nextParams) {
                    delete nextParams[pk];
                    targetNodeMutated = true;
                  }
                } else if (nextParams[pk] !== pv) {
                  nextParams[pk] = pv;
                  targetNodeMutated = true;
                }
              }
              tNd.data.params = nextParams;
            }
          }
        }
      });

      if (check.adaptationNotice) {
        useRuntimeStore.getState().showToast(check.adaptationNotice, 'info');
      }

      const canvasId = get().activeCanvasId;
      if (canvasId) {
        const related = changes(targetNodeMutated ? [edge.target] : [], reSlottedEdgesPayload);
        void enqueueNodeMutation(edge.target, () =>
          updateCanvasEdgeApi(canvasId, edgeId, {
            ...related,
            expected: edgeExpected(edge),
            edge_meta: { slot: persistedMeta.slot ?? null },
          }),
        );
      }
      return true;
    },
  };
}
