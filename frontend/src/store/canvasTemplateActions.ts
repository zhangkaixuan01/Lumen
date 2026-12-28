import { placeGraphCopies } from '@/lib/viewportGeometry';
import { stripEdgeMetaForApi } from '@/lib/edgeMetadata';
import { createCanvasEdgeApi, createCanvasNodeApi, deleteCanvasEdgeApi } from '@/lib/api';
import { sanitizeTemplateCharacterCard, sanitizeTemplateNodeParams } from '@/lib/templateSerializer';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import type {
  CharacterCardItem,
  LumenEdge,
  LumenEdgeData,
  LumenGroupNode,
  LumenMediaNode,
  LumenNode,
  MediaNodeData,
  TextCardColor,
} from '@/types/canvas';
import { resolveUniqueDefaultTitle, makeId } from './canvasMapping';
import { getCanvasSessionGeneration, nodePatchQueue } from './canvasSession';
import { buildNewMediaNode } from './canvasNodeFactory';
import { type CanvasStoreState, type CanvasActionContext } from './canvasState';

type Actions = Pick<CanvasStoreState, 'applyWorkflowTemplate'>;

export function createCanvasTemplateActions(context: CanvasActionContext): Actions {
  const { set, get, runWithoutTemporalHistory, enqueueNodeMutation } = context;
  return {
    applyWorkflowTemplate: (template, centerPos) => {
      if (!get().canEditActiveCanvas) return;
      const graphDataRec = (template.graph_data ?? {}) as Record<string, unknown>;
      const specs = template.graph_data?.nodes ?? [];
      const extraGroups = Array.isArray(graphDataRec.groups)
        ? (graphDataRec.groups as Record<string, unknown>[])
        : [];
      const edgeSpecs = template.graph_data?.edges ?? [];
      if (specs.length === 0 && extraGroups.length === 0) return;

      // Normalize negative (minDx, minDy) across all template groups & nodes
      let minDx = 0;
      let minDy = 0;
      for (const item of [...(specs as unknown as Record<string, unknown>[]), ...extraGroups]) {
        const rawDx = Number(item.dx ?? item.position_x ?? 0);
        const rawDy = Number(item.dy ?? item.position_y ?? 0);
        if (Number.isFinite(rawDx) && rawDx < minDx) minDx = rawDx;
        if (Number.isFinite(rawDy) && rawDy < minDy) minDy = rawDy;
      }

      const EPHEMERAL_PARAM_KEYS = [
        'first_frame_url',
        'last_frame_url',
        'mask_url',
        'mask_bbox_pct',
      ] as const;

      const keyToId: Record<string, string> = {};
      const createdIds: string[] = [];
      const embeddedGroupSpecs: {
        rawKey: string;
        title: string;
        color: string;
        dx: number;
        dy: number;
        width: number;
        height: number;
        rawMemberIds: string[];
      }[] = [];

      for (const grpItem of extraGroups) {
        const gCfg =
          grpItem.config && typeof grpItem.config === 'object'
            ? (grpItem.config as Record<string, unknown>)
            : {};
        const rawMembers = Array.isArray(grpItem.member_node_ids)
          ? grpItem.member_node_ids.map(String)
          : Array.isArray(gCfg.member_node_ids)
            ? gCfg.member_node_ids.map(String)
            : [];
        embeddedGroupSpecs.push({
          rawKey: String(grpItem.key ?? grpItem.id ?? ''),
          title: String(grpItem.title || '新建组'),
          color: String(grpItem.group_color ?? gCfg.group_color ?? 'slate'),
          dx: (Number(grpItem.dx ?? grpItem.position_x ?? 0) || 0) - minDx,
          dy: (Number(grpItem.dy ?? grpItem.position_y ?? 0) || 0) - minDy,
          width: Math.max(360, Number(grpItem.width ?? 560) || 560),
          height: Math.max(290, Number(grpItem.height ?? 340) || 340),
          rawMemberIds: rawMembers,
        });
      }

      const effectiveTemplateSpace: 'personal' | 'team' =
        template.space_type === 'team' || get().activeSpaceType === 'team' ? 'team' : 'personal';
      const titlePool: LumenNode[] = [...get().nodes];
      const pendingMediaNodes: {
        node: LumenMediaNode;
        apiPayload: Parameters<typeof createCanvasNodeApi>[1];
        hasSeedOutput: boolean;
      }[] = [];

      for (const sp of specs) {
        const spRec = sp as unknown as Record<string, unknown>;
        const spCfg =
          spRec.config && typeof spRec.config === 'object'
            ? (spRec.config as Record<string, unknown>)
            : {};
        const isEmbeddedGroup = Boolean(spRec.is_group || spCfg.is_group);
        const normDx = (Number(sp.dx ?? spRec.position_x ?? 0) || 0) - minDx;
        const normDy = (Number(sp.dy ?? spRec.position_y ?? 0) || 0) - minDy;
        const specKey = String(sp.key ?? spRec.id ?? '');

        if (isEmbeddedGroup) {
          const rawMembers = Array.isArray(spRec.member_node_ids)
            ? spRec.member_node_ids.map(String)
            : Array.isArray(spCfg.member_node_ids)
              ? spCfg.member_node_ids.map(String)
              : [];
          embeddedGroupSpecs.push({
            rawKey: specKey,
            title: sp.title || '新建组',
            color: String(spRec.group_color ?? spCfg.group_color ?? 'slate'),
            dx: normDx,
            dy: normDy,
            width: Math.max(360, Number(spRec.width ?? 560) || 560),
            height: Math.max(290, Number(spRec.height ?? 340) || 340),
            rawMemberIds: rawMembers,
          });
          continue;
        }

        const pos = { x: centerPos.x + normDx, y: centerPos.y + normDy };
        const rawMergedParams: Record<string, unknown> = {
          ...(spCfg.params && typeof spCfg.params === 'object'
            ? (spCfg.params as Record<string, unknown>)
            : {}),
          ...(sp.params ?? {}),
        };
        for (const ek of EPHEMERAL_PARAM_KEYS) {
          delete rawMergedParams[ek];
        }
        const clonedParams = sanitizeTemplateNodeParams(rawMergedParams, {
          keepMediaUrls: true,
          stripEphemeralFrames: true,
          spaceType: effectiveTemplateSpace,
        });

        // Strip media output URLs on non-text template nodes; preserve text output on text nodes
        const rawOut =
          spRec.output && typeof spRec.output === 'object'
            ? (spRec.output as Record<string, unknown>)
            : undefined;
        const seedText =
          sp.node_type === 'text'
            ? typeof sp.text === 'string' && sp.text.trim()
              ? sp.text
              : typeof rawOut?.text === 'string' && rawOut.text.trim()
                ? rawOut.text
                : undefined
            : undefined;
        const hasSeedOutput = Boolean(seedText);
        const resolvedPrompt =
          sp.prompt !== undefined
            ? sp.prompt
            : typeof spCfg.prompt === 'string'
              ? spCfg.prompt
              : '';
        const resolvedModel =
          sp.model ?? (typeof spCfg.model === 'string' ? spCfg.model : undefined);
        const resolvedCardColor =
          sp.card_color ??
          (typeof spCfg.card_color === 'string'
            ? (spCfg.card_color as TextCardColor)
            : 'default');

        const built = buildNewMediaNode(titlePool, sp.node_type, pos, {
          title: sp.title,
          executionMode: 'manual',
          prompt: resolvedPrompt,
          ...(resolvedModel ? { model: resolvedModel } : {}),
          cardColor: resolvedCardColor,
          params: clonedParams,
          ...(hasSeedOutput
            ? {
                output: {
                  prompt: resolvedPrompt || sp.title,
                  text: seedText,
                  active_version: 1,
                  versions: [
                    {
                      version: 1,
                      prompt: resolvedPrompt || sp.title,
                      created_at: new Date().toISOString(),
                      text: seedText,
                    },
                  ],
                } as MediaNodeData['output'],
              }
            : {}),
        });
        const nid = built.node.id;
        titlePool.push(built.node);
        pendingMediaNodes.push({ ...built, hasSeedOutput });
        if (specKey && nid) {
          keyToId[specKey] = nid;
        }
        if (typeof spRec.id === 'string' && spRec.id && nid) {
          keyToId[spRec.id] = nid;
        }
        if (nid) {
          createdIds.push(nid);
        }
      }

      const pendingEdges: {
        edge: LumenEdge;
        source: string;
        target: string;
        sourceHandle: string | null;
        targetHandle: string | null;
        edgeMeta: Record<string, unknown>;
      }[] = [];

      for (const es of edgeSpecs) {
        const sId = keyToId[es.source];
        const tId = keyToId[es.target];
        if (sId && tId && sId !== tId) {
          const newEdgeId = makeId('edg');
          const createdAtIso = new Date().toISOString();
          const edgeMeta = stripEdgeMetaForApi(es.edge_meta);
          pendingEdges.push({
            edge: {
              id: newEdgeId,
              type: 'scissorEdge',
              source: sId,
              target: tId,
              sourceHandle: es.source_handle ?? undefined,
              targetHandle: es.target_handle ?? undefined,
              animated: false,
              data: { ...edgeMeta, created_at: createdAtIso } as LumenEdgeData,
            },
            source: sId,
            target: tId,
            sourceHandle: es.source_handle ?? null,
            targetHandle: es.target_handle ?? null,
            edgeMeta,
          });
        }
      }

      const pendingGroups: {
        node: LumenGroupNode;
        apiPayload: Parameters<typeof createCanvasNodeApi>[1];
      }[] = [];
      let deselectExistingForAutoWrap = false;

      if (embeddedGroupSpecs.length > 0) {
        for (const gs of embeddedGroupSpecs) {
          const groupId = makeId('nod_grp');
          const groupTitle = resolveUniqueDefaultTitle(titlePool, gs.title);
          const mappedMembers = gs.rawMemberIds
            .map((m) => keyToId[m])
            .filter((x): x is string => Boolean(x));
          const gx = centerPos.x + gs.dx;
          const gy = centerPos.y + gs.dy;
          const grpNode: LumenGroupNode = {
            id: groupId,
            type: 'groupNode',
            position: { x: gx, y: gy },
            style: { width: gs.width, height: gs.height, zIndex: -1 },
            data: {
              title: groupTitle,
              color: gs.color,
              memberNodeIds: mappedMembers,
            },
          };
          titlePool.push(grpNode);
          pendingGroups.push({
            node: grpNode,
            apiPayload: {
              id: groupId,
              node_type: 'text',
              title: groupTitle,
              position_x: gx,
              position_y: gy,
              width: gs.width,
              height: gs.height,
              config: {
                is_group: true,
                group_color: gs.color,
                member_node_ids: mappedMembers,
              },
            },
          });
          if (gs.rawKey) {
            keyToId[gs.rawKey] = groupId;
          }
        }
      } else if (createdIds.length > 0 && graphDataRec.wrap_group !== false) {
        // 模板中的节点和连线作为一个节点组加入当前画布（连带保留模板分组标题与背景色）
        const targets = pendingMediaNodes.map((item) => item.node);
        const minX = Math.min(...targets.map((n) => n.position.x)) - 20;
        const minY = Math.min(...targets.map((n) => n.position.y)) - 38;
        const maxX = Math.max(...targets.map((n) => n.position.x + 272)) + 20;
        const maxY = Math.max(...targets.map((n) => n.position.y + 255)) + 20;
        const width = Math.max(360, maxX - minX);
        const height = Math.max(290, maxY - minY);
        const groupId = makeId('nod_grp');
        const rawGroupTitle =
          (template.graph_data?.group_title || template.name || '新建组').trim() || '新建组';
        const groupTitle = resolveUniqueDefaultTitle(titlePool, rawGroupTitle);
        const groupColor = template.graph_data?.group_color || 'slate';
        const grpNode: LumenGroupNode = {
          id: groupId,
          type: 'groupNode',
          position: { x: minX, y: minY },
          selected: true,
          style: { width, height, zIndex: -1 },
          data: {
            title: groupTitle,
            color: groupColor,
            memberNodeIds: createdIds,
          },
        };
        deselectExistingForAutoWrap = true;
        pendingGroups.push({
          node: grpNode,
          apiPayload: {
            id: groupId,
            node_type: 'text',
            title: groupTitle,
            position_x: minX,
            position_y: minY,
            width,
            height,
            config: {
              is_group: true,
              group_color: groupColor,
              member_node_ids: createdIds,
            },
          },
        });
      }

      // Batch all template nodes, edges, and groups into a SINGLE undo snapshot entry
      placeGraphCopies([...pendingMediaNodes, ...pendingGroups], get().nodes);
      set((state) => {
        if (deselectExistingForAutoWrap) {
          for (const nd of state.nodes) {
            if (nd.selected) nd.selected = false;
          }
          for (const edge of state.edges) {
            if (edge.selected) edge.selected = false;
          }
        }
        for (const item of pendingMediaNodes) {
          state.nodes.push(item.node);
        }
        for (const item of pendingEdges) {
          state.edges.push(item.edge);
        }
        for (const item of pendingGroups) {
          state.nodes.unshift(item.node);
        }
      });

      for (const item of pendingMediaNodes) {
        if (item.hasSeedOutput) {
          useRuntimeStore
            .getState()
            .setNodeRuntime(item.node.id, { status: 'done', progress: 100 });
        }
      }

      const canvasId = get().activeCanvasId;
      if (canvasId) {
        for (const item of pendingMediaNodes) {
          void enqueueNodeMutation(item.node.id, () =>
            createCanvasNodeApi(canvasId, item.apiPayload),
          );
        }
        const generation = getCanvasSessionGeneration();
        for (const item of pendingEdges) {
          const newEdgeId = item.edge.id;
          const prevSrcMutation = nodePatchQueue.get(item.source);
          void enqueueNodeMutation(item.target, async () => {
            if (prevSrcMutation) {
              await prevSrcMutation.catch(() => {});
              if (generation !== getCanvasSessionGeneration()) return;
            }
            const createdEdge = await createCanvasEdgeApi(canvasId, {
              id: newEdgeId,
              source_node_id: item.source,
              target_node_id: item.target,
              source_handle: item.sourceHandle,
              target_handle: item.targetHandle,
              ...(Object.keys(item.edgeMeta).length > 0 ? { edge_meta: item.edgeMeta } : {}),
            });
            if (createdEdge && (createdEdge.id !== newEdgeId || createdEdge.created_at)) {
              if (generation !== getCanvasSessionGeneration() || get().activeCanvasId !== canvasId) return;
              let edgeFound = false;
              runWithoutTemporalHistory(() => {
                set((state) => {
                  if (state.activeCanvasId !== canvasId) return;
                  const idx = state.edges.findIndex((e) => e.id === newEdgeId);
                  if (idx >= 0) {
                    edgeFound = true;
                    if (createdEdge.id && createdEdge.id !== newEdgeId) {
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
                createdEdge.id !== newEdgeId
              ) {
                deleteCanvasEdgeApi(canvasId, createdEdge.id).catch(() => {});
              }
            }
          });
        }
        for (const item of pendingGroups) {
          void enqueueNodeMutation(item.node.id, () =>
            createCanvasNodeApi(canvasId, item.apiPayload),
          );
        }
      }

      const tplCards = template.graph_data?.character_cards;
      if (Array.isArray(tplCards) && tplCards.length > 0) {
        const curCanvasCards = get().canvasCharacterCards;
        const curFolderCards = get().folderCharacterCards;
        const existingNames = new Set(
          [...curFolderCards, ...curCanvasCards]
            .map((c) => (c?.name || '').trim().toLowerCase())
            .filter(Boolean),
        );
        const missingCards: CharacterCardItem[] = [];
        for (const rawCard of tplCards) {
          const nm = (rawCard?.name || '').trim();
          if (!nm) continue;
          const lower = nm.toLowerCase();
          if (existingNames.has(lower)) continue;
          existingNames.add(lower);
          const sanitizedCard = sanitizeTemplateCharacterCard(rawCard, {
            spaceType: effectiveTemplateSpace,
          });
          missingCards.push({
            ...sanitizedCard,
            id: sanitizedCard.id || makeId('chr'),
            name: nm,
            description: sanitizedCard.description ?? '',
            reference_image_urls: Array.isArray(sanitizedCard.reference_image_urls)
              ? [...sanitizedCard.reference_image_urls]
              : [],
            source_node_ids: Array.isArray(rawCard.source_node_ids)
              ? rawCard.source_node_ids
                  .map((sid) => keyToId[sid])
                  .filter((x): x is string => Boolean(x))
              : [],
          });
        }
        if (missingCards.length > 0) {
          const mergedCards = [...curCanvasCards, ...missingCards];
          if (canvasId) {
            void get()
              .saveCanvasCharacterCards(mergedCards, canvasId)
              .catch(() => {});
          } else {
            runWithoutTemporalHistory(() => {
              set((state) => {
                state.canvasCharacterCards = mergedCards;
              });
            });
          }
        }
      }
    },
  };
}
