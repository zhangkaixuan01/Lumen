import { useEffect } from 'react';
import { useRequestEditModalStore } from '@/components/common/RequestEditPermissionModal';
import {
  createCanvasEdgeApi,
  createCanvasNodeApi,
  deleteCanvasEdgeApi,
  deleteCanvasNodeApi,
  updateCanvasEdgeApi,
  updateCanvasNodeApi,
  uploadAssetFile,
} from '@/lib/api';
import {
  enqueueNodeMutation,
  flushPendingNodeMutations,
  useCanvasStore,
} from '@/store/useCanvasStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import type { LumenNode, NodeModality } from '@/types/canvas';

let temporalGraphSyncChain: Promise<void> = Promise.resolve();

function enqueueTemporalGraphSync(task: () => Promise<void>): void {
  temporalGraphSyncChain = temporalGraphSyncChain
    .catch(() => {})
    .then(task)
    .catch(() => {});
}

function buildNodeCreatePayloadFromLumen(n: LumenNode) {
  if (n.type === 'groupNode') {
    return {
      id: n.id,
      node_type: 'text' as NodeModality,
      title: n.data.title || '新建组',
      status: 'idle' as const,
      execution_mode: 'manual' as const,
      position_x: n.position.x,
      position_y: n.position.y,
      width: Number(n.style?.width ?? 560),
      height: Number(n.style?.height ?? 340),
      config: {
        is_group: true,
        group_color: n.data.color ?? 'slate',
        member_node_ids: n.data.memberNodeIds ?? [],
      },
      output: {},
    };
  }
  const d = n.data;
  const hasOutput = Boolean(
    d.output && (d.output.url || d.output.thumbnail_url || d.output.text),
  );
  return {
    id: n.id,
    node_type: d.modality,
    title: d.title || d.modality,
    status: (hasOutput ? 'done' : 'idle') as 'done' | 'idle',
    execution_mode: d.executionMode ?? 'manual',
    position_x: n.position.x,
    position_y: n.position.y,
    ...(d.cardWidth ? { width: d.cardWidth } : {}),
    ...(d.cardHeight ? { height: d.cardHeight } : {}),
    config: {
      prompt: d.prompt ?? '',
      model: d.model ?? null,
      params: d.params ?? {},
      pin_color: d.pinColor ?? null,
      pin_colors: d.pinColors ?? [],
      card_color: d.cardColor ?? 'default',
      locked: Boolean(d.locked),
      agent_name: d.agentName,
      agent_color: d.agentColor,
    },
    output: (d.output as Record<string, unknown> | undefined) ?? {},
  };
}

function isEditableElement(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) return false;
  const tag = target.tagName;
  if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT') return true;
  if (target.isContentEditable || target.closest('[contenteditable="true"]')) return true;
  return false;
}

export function useCanvasHotkeys(opts: {
  getViewportCenter: () => { x: number; y: number };
}) {
  const { getViewportCenter } = opts;

  useEffect(() => {
    let pasteHandledInTick = false;

    const handleCaptureKeyDown = (e: KeyboardEvent) => {
      if (e.defaultPrevented || e.isComposing || e.keyCode === 229) return;
      if (e.metaKey || e.ctrlKey || e.altKey) return;
      if (e.key !== '?') return;
      const runtime = useRuntimeStore.getState();
      if (
        runtime.shortcutsModalOpen &&
        !runtime.settingsModalOpen &&
        !useRequestEditModalStore.getState().target &&
        !isEditableElement(e.target)
      ) {
        e.preventDefault();
        e.stopPropagation();
        runtime.setShortcutsModalOpen(false);
      }
    };

    const handleKeyDown = (e: KeyboardEvent) => {
      if (e.defaultPrevented || e.isComposing || e.keyCode === 229) return;
      const runtime = useRuntimeStore.getState();
      const canvas = useCanvasStore.getState();
      const mod = e.metaKey || e.ctrlKey;

      // Allow '?' to toggle ShortcutsModal closed even when [aria-modal="true"] is mounted
      if (
        !mod &&
        !e.altKey &&
        e.key === '?' &&
        runtime.shortcutsModalOpen &&
        !runtime.settingsModalOpen &&
        !useRequestEditModalStore.getState().target &&
        !isEditableElement(e.target)
      ) {
        e.preventDefault();
        runtime.setShortcutsModalOpen(false);
        return;
      }

      // Modals and studio editors own the keyboard while open (prevent accidental canvas actions)
      if (
        runtime.settingsModalOpen ||
        Boolean(useRequestEditModalStore.getState().target) ||
        Boolean(document.querySelector('[aria-modal="true"]'))
      ) {
        return;
      }
      if (
        runtime.shortcutsModalOpen ||
        runtime.shareModalOpen ||
        runtime.searchModalOpen ||
        runtime.commentsModalOpen ||
        runtime.storyboardOpen ||
        runtime.characterModalOpen ||
        Boolean(runtime.saveTemplateModalNodeIds) ||
        Boolean(runtime.imageStudioNodeId) ||
        Boolean(runtime.videoStudioNodeId) ||
        Boolean(runtime.audioStudioNodeId)
      ) {
        return;
      }

      // Esc closes modals / tool modes or exits Space-panning
      if (e.key === 'Escape') {
        if (
          e.defaultPrevented ||
          document.querySelector('[data-lumen-memory-popover="true"]') ||
          document.querySelector('[data-notification-bell-open="true"]')
        ) {
          return;
        }
        if (runtime.refPickSession) {
          return;
        }
        if (runtime.spacePanning) {
          runtime.setSpacePanning(false);
        }
        if (runtime.fullscreenNodeId) {
          runtime.openFullscreenNode(null);
          return;
        }
        if (runtime.canvasToolMode === 'annotate') {
          return;
        }
        if (runtime.canvasToolMode !== 'select') {
          runtime.setCanvasToolMode('select');
          return;
        }
      }

      // Modifier shortcuts work globally on canvas
      if (mod && e.key === '\\') {
        e.preventDefault();
        runtime.setSidebarCollapsed((v) => !v);
        return;
      }
      if (mod && e.key.toLowerCase() === 'j') {
        e.preventDefault();
        canvas.setReceptionOpen(!canvas.receptionOpen);
        return;
      }
      if (mod && (e.key.toLowerCase() === 'f' || e.key.toLowerCase() === 'k')) {
        e.preventDefault();
        runtime.setSearchModalOpen(true);
        return;
      }

      // Guard all single-key & edit shortcuts when typing inside inputs/modals or picking references
      if (runtime.refPickSession) return;
      if (isEditableElement(e.target)) return;

      const runTemporalHistoryStep = (mode: 'undo' | 'redo') => {
        const beforeCanvas = useCanvasStore.getState();
        const prevNodes = new Map(
          beforeCanvas.nodes.map((n) => [
            n.id,
            {
              x: n.position.x,
              y: n.position.y,
              w: n.type === 'groupNode' ? Number(n.style?.width ?? 0) : undefined,
              h: n.type === 'groupNode' ? Number(n.style?.height ?? 0) : undefined,
              model: n.type === 'mediaNode' ? n.data.model : undefined,
              paramsJson:
                n.type === 'mediaNode' ? JSON.stringify(n.data.params ?? {}) : undefined,
            },
          ]),
        );
        const stripEdgeCreatedAt = (raw?: unknown): Record<string, unknown> => {
          const next =
            raw && typeof raw === 'object' ? { ...(raw as Record<string, unknown>) } : {};
          delete next.created_at;
          return next;
        };
        const prevEdges = new Map(
          beforeCanvas.edges.map((ed) => [
            ed.id,
            {
              source: ed.source,
              target: ed.target,
              sourceHandle: ed.sourceHandle ?? null,
              targetHandle: ed.targetHandle ?? null,
              metaJson: JSON.stringify(stripEdgeCreatedAt(ed.data)),
            },
          ]),
        );

        const temporalState = useCanvasStore.temporal.getState();
        if (mode === 'redo') {
          temporalState.redo();
        } else {
          temporalState.undo();
        }

        const afterState = useCanvasStore.getState();
        const cid = afterState.activeCanvasId;
        if (!cid) return;

        const afterNodeIds = new Set(afterState.nodes.map((n) => n.id));
        const removedNodeIds: string[] = [];
        for (const [oldNid] of prevNodes) {
          if (!afterNodeIds.has(oldNid)) {
            removedNodeIds.push(oldNid);
          }
        }
        const createdNodesSnapshot = afterState.nodes.filter((n) => !prevNodes.has(n.id));

        for (const n of afterState.nodes) {
          const prev = prevNodes.get(n.id);
          if (!prev) continue;
          const gw = n.type === 'groupNode' ? Number(n.style?.width ?? 0) : undefined;
          const gh = n.type === 'groupNode' ? Number(n.style?.height ?? 0) : undefined;
          const posChanged = prev.x !== n.position.x || prev.y !== n.position.y;
          const sizeChanged = n.type === 'groupNode' && (prev.w !== gw || prev.h !== gh);
          const nextParamsJson =
            n.type === 'mediaNode' ? JSON.stringify(n.data.params ?? {}) : undefined;
          const cfgChanged =
            n.type === 'mediaNode' &&
            (prev.model !== n.data.model || prev.paramsJson !== nextParamsJson);
          if (posChanged || sizeChanged || cfgChanged) {
            const patchPayload = {
              ...(posChanged ? { position_x: n.position.x, position_y: n.position.y } : {}),
              ...(sizeChanged && gw && gh ? { width: gw, height: gh } : {}),
              ...(cfgChanged && n.type === 'mediaNode'
                ? {
                    config: {
                      prompt: n.data.prompt,
                      model: n.data.model ?? null,
                      params: n.data.params ?? {},
                      pin_color: n.data.pinColor ?? null,
                      pin_colors: n.data.pinColors ?? [],
                      card_color: n.data.cardColor ?? 'default',
                      locked: Boolean(n.data.locked),
                      agent_name: n.data.agentName,
                      agent_color: n.data.agentColor,
                    },
                  }
                : {}),
            };
            void enqueueNodeMutation(n.id, () => updateCanvasNodeApi(cid, n.id, patchPayload));
          }
        }

        // Serialize node create/delete + edge delete/create/update strictly in causal order
        const afterEdgeIds = new Set(afterState.edges.map((ed) => ed.id));
        const removedEdgeIds: string[] = [];
        for (const [oldId] of prevEdges) {
          if (!afterEdgeIds.has(oldId)) {
            removedEdgeIds.push(oldId);
          }
        }
        const edgesSnapshot = afterState.edges
          .filter((ed) => afterNodeIds.has(ed.source) && afterNodeIds.has(ed.target))
          .map((ed) => {
            const curMeta = stripEdgeCreatedAt(ed.data);
            return {
              id: ed.id,
              source: ed.source,
              target: ed.target,
              sourceHandle: ed.sourceHandle ?? null,
              targetHandle: ed.targetHandle ?? null,
              slot: ed.data?.slot ?? null,
              curMeta,
              curMetaJson: JSON.stringify(curMeta),
              prevEd: prevEdges.get(ed.id),
            };
          });

        enqueueTemporalGraphSync(async () => {
          await flushPendingNodeMutations();
          // 1. Delete removed edges first
          for (const oldEdgeId of removedEdgeIds) {
            await deleteCanvasEdgeApi(cid, oldEdgeId).catch(() => {});
          }
          // 2. Delete removed nodes (`force=true`)
          for (const oldNid of removedNodeIds) {
            await deleteCanvasNodeApi(cid, oldNid, true).catch(() => {});
          }
          // 3. Recreate restored nodes BEFORE restoring edges referencing them
          for (const newNd of createdNodesSnapshot) {
            await createCanvasNodeApi(cid, buildNodeCreatePayloadFromLumen(newNd)).catch(() => {});
          }
          // 4. Create / update restored or modified edges
          for (const item of edgesSnapshot) {
            if (!item.prevEd) {
              await createCanvasEdgeApi(cid, {
                id: item.id,
                source_node_id: item.source,
                target_node_id: item.target,
                source_handle: item.sourceHandle,
                target_handle: item.targetHandle,
                ...(Object.keys(item.curMeta).length > 0 ? { edge_meta: item.curMeta } : {}),
              }).catch(() => {});
            } else {
              const endpointDiff =
                item.prevEd.source !== item.source || item.prevEd.target !== item.target;
              const handleDiff =
                item.prevEd.sourceHandle !== item.sourceHandle ||
                item.prevEd.targetHandle !== item.targetHandle;
              if (endpointDiff) {
                await deleteCanvasEdgeApi(cid, item.id).catch(() => {});
                await createCanvasEdgeApi(cid, {
                  id: item.id,
                  source_node_id: item.source,
                  target_node_id: item.target,
                  source_handle: item.sourceHandle,
                  target_handle: item.targetHandle,
                  ...(Object.keys(item.curMeta).length > 0 ? { edge_meta: item.curMeta } : {}),
                }).catch(() => {});
              } else if (handleDiff || item.prevEd.metaJson !== item.curMetaJson) {
                await updateCanvasEdgeApi(cid, item.id, {
                  source_handle: item.sourceHandle,
                  target_handle: item.targetHandle,
                  edge_meta: { ...item.curMeta, slot: item.slot },
                }).catch(() => {});
              }
            }
          }
        });
      };

      // Undo / Redo via zundo temporal store
      if (mod && e.key.toLowerCase() === 'z') {
        if (!canvas.canEditActiveCanvas) return;
        e.preventDefault();
        runTemporalHistoryStep(e.shiftKey ? 'redo' : 'undo');
        return;
      }

      // Undo / Redo via zundo temporal store (Ctrl+Y fallback)
      if (mod && e.key.toLowerCase() === 'y') {
        if (!canvas.canEditActiveCanvas) return;
        e.preventDefault();
        runTemporalHistoryStep('redo');
        return;
      }

      // Copy selected canvas nodes (preserve native copy when user highlights text)
      if (mod && e.key.toLowerCase() === 'c') {
        const selText = window.getSelection()?.toString() ?? '';
        if (!selText) {
          const copied = canvas.copySelectedNodes();
          if (copied > 0) {
            e.preventDefault();
          }
        }
        return;
      }

      // Duplicate selected canvas nodes (Ctrl+D)
      if (mod && e.key.toLowerCase() === 'd') {
        if (!canvas.canEditActiveCanvas) return;
        const selMedia = canvas.nodes.filter((n) => n.selected && !n.hidden && n.type === 'mediaNode');
        if (selMedia.length === 1) {
          e.preventDefault();
          canvas.duplicateNode(selMedia[0].id);
        }
        return;
      }

      // Group selected canvas nodes (Ctrl+G)
      if (mod && e.key.toLowerCase() === 'g') {
        if (!canvas.canEditActiveCanvas) return;
        const selMediaIds = canvas.nodes
          .filter((n) => n.selected && !n.hidden && n.type === 'mediaNode')
          .map((n) => n.id);
        if (selMediaIds.length >= 2) {
          e.preventDefault();
          canvas.groupSelectedNodes(selMediaIds);
        }
        return;
      }

      // Paste canvas nodes fallback when browser does not fire a 'paste' event on canvas focus
      if (mod && e.key.toLowerCase() === 'v') {
        if (!canvas.canEditActiveCanvas) return;
        pasteHandledInTick = false;
        window.setTimeout(() => {
          if (
            !pasteHandledInTick &&
            useCanvasStore.getState().canEditActiveCanvas &&
            useCanvasStore.getState().clipboardNodes.length > 0
          ) {
            useCanvasStore.getState().pasteClipboardNodes();
          }
        }, 0);
        return;
      }

      if (mod || e.altKey) return;

      // Hold Space for temporary hand-panning mode
      if (e.code === 'Space') {
        if (!runtime.fullscreenNodeId) {
          e.preventDefault();
          if (!e.repeat && !runtime.spacePanning) {
            runtime.setSpacePanning(true);
          }
        }
        return;
      }

      // Single-letter canvas shortcuts (when no fullscreen viewer is open)
      if (runtime.fullscreenNodeId) {
        if (e.key.toLowerCase() === 'e' && canvas.canEditActiveCanvas) {
          e.preventDefault();
          runtime.openFullscreenNode(runtime.fullscreenNodeId, true);
        }
        return;
      }

      // View-only shortcuts allowed in read-only mode
      if (e.key === 'p' || e.key === 'P') {
        e.preventDefault();
        runtime.openSettingsModal(true, 'preferences');
        return;
      }
      if (e.key === 'l' || e.key === 'L') {
        e.preventDefault();
        if (runtime.assetDrawerOpen && runtime.libraryTab === 'assets') {
          runtime.setAssetDrawerOpen(false);
        } else {
          runtime.openLibraryDrawer(true, 'assets');
        }
        return;
      }
      if (e.key === 'm' || e.key === 'M') {
        e.preventDefault();
        runtime.setMinimapVisible((v) => !v);
        return;
      }
      if (e.key === '?') {
        e.preventDefault();
        runtime.setShortcutsModalOpen((v) => !v);
        return;
      }

      // Guard all mutating single-key shortcuts when read-only
      if (!canvas.canEditActiveCanvas) {
        return;
      }

      switch (e.key) {
        case '/':
          e.preventDefault();
          if (canvas.receptionOpen) {
            document.querySelector<HTMLTextAreaElement>('[data-reception-input]')?.focus();
          } else {
            runtime.triggerComposerExpand();
          }
          break;
        case 'a':
        case 'A':
          e.preventDefault();
          runtime.setCanvasToolMode(runtime.canvasToolMode === 'annotate' ? 'select' : 'annotate');
          break;
        case 'c':
        case 'C':
          e.preventDefault();
          runtime.setCanvasToolMode(runtime.canvasToolMode === 'comment' ? 'select' : 'comment');
          break;
        case 'n':
        case 'N':
          e.preventDefault();
          runtime.triggerAddMenu();
          break;
        case 't':
        case 'T':
          e.preventDefault();
          canvas.addNode('text', getViewportCenter());
          break;
        case 'i':
        case 'I':
          e.preventDefault();
          canvas.addNode('image', getViewportCenter());
          break;
        case 'v':
        case 'V':
          e.preventDefault();
          canvas.addNode('video', getViewportCenter());
          break;
        case 'u':
        case 'U':
          e.preventDefault();
          runtime.triggerCanvasUpload();
          break;
        case 'Delete':
        case 'Backspace': {
          const allNodes = canvas.nodes;
          const selNodes = allNodes.filter((n) => n.selected && !n.hidden);
          const selEdgeIds = canvas.edges.filter((ed) => ed.selected).map((ed) => ed.id);
          if (selNodes.length > 0 || selEdgeIds.length > 0) {
            e.preventDefault();
            if (selNodes.length > 0) {
              const visNodeIdSet = new Set(
                allNodes.filter((n) => !n.hidden && n.type !== 'groupNode').map((n) => n.id),
              );
              const selContentSet = new Set(
                selNodes.filter((n) => n.type !== 'groupNode').map((n) => n.id),
              );
              let hasPartialGroup = false;
              const wholeGroupIds: string[] = [];
              if (selContentSet.size > 0) {
                for (const nd of allNodes) {
                  if (nd.type === 'groupNode') {
                    const visMembers = (nd.data.memberNodeIds ?? []).filter((mid) =>
                      visNodeIdSet.has(mid),
                    );
                    if (visMembers.length === 0) continue;
                    const inSel = visMembers.filter((mid) => selContentSet.has(mid)).length;
                    if (inSel > 0 && inSel < visMembers.length) {
                      hasPartialGroup = true;
                      break;
                    }
                    if (inSel === visMembers.length) {
                      wholeGroupIds.push(nd.id);
                    }
                  }
                }
              }
              if (!hasPartialGroup) {
                const idsToDelete = Array.from(
                  new Set([...selNodes.map((n) => n.id), ...wholeGroupIds]),
                );
                canvas.removeNodes(idsToDelete);
              }
            }
            for (const eid of selEdgeIds) {
              canvas.removeEdge(eid);
            }
          }
          break;
        }
        default:
          break;
      }
    };

    const handleKeyUp = (e: KeyboardEvent) => {
      if (e.code === 'Space' && useRuntimeStore.getState().spacePanning) {
        e.preventDefault();
        useRuntimeStore.getState().setSpacePanning(false);
      }
    };

    const handleWindowBlur = () => {
      if (useRuntimeStore.getState().spacePanning) {
        useRuntimeStore.getState().setSpacePanning(false);
      }
    };

    const handlePaste = async (e: ClipboardEvent) => {
      if (isEditableElement(e.target)) return;
      if (
        useRuntimeStore.getState().settingsModalOpen ||
        Boolean(useRequestEditModalStore.getState().target) ||
        Boolean(document.querySelector('[aria-modal="true"]'))
      ) {
        return;
      }
      if (!useCanvasStore.getState().canEditActiveCanvas) return;
      pasteHandledInTick = true;
      const files = Array.from(e.clipboardData?.files ?? []);
      if (files.length > 0) {
        e.preventDefault();
        const center = getViewportCenter();
        for (let idx = 0; idx < files.length; idx += 1) {
          const file = files[idx];
          try {
            const uploaded = await uploadAssetFile(file);
            const mType: NodeModality = file.type.startsWith('video/')
              ? 'video'
              : file.type.startsWith('audio/')
                ? 'audio'
                : 'image';
            const nid = useCanvasStore.getState().addNode(
              mType,
              { x: center.x + idx * 44, y: center.y + idx * 44 },
              {
                title: file.name.slice(0, 32),
                executionMode: 'manual',
                params: { is_uploaded: true },
                output: {
                  url: uploaded.url,
                  thumbnail_url: uploaded.thumbnail_url,
                  active_version: 1,
                  versions: [
                    {
                      version: 1,
                      prompt: `粘贴上传: ${file.name}`,
                      created_at: new Date().toISOString(),
                      url: uploaded.url,
                      thumbnail_url: uploaded.thumbnail_url,
                    },
                  ],
                },
              },
            );
            if (nid) {
              useRuntimeStore.getState().setNodeRuntime(nid, { status: 'done', progress: 100 });
            }
          } catch {
            // ignore upload errors on paste
          }
        }
        return;
      }

      if (useCanvasStore.getState().clipboardNodes.length > 0) {
        e.preventDefault();
        useCanvasStore.getState().pasteClipboardNodes();
      }
    };

    window.addEventListener('keydown', handleCaptureKeyDown, true);
    window.addEventListener('keydown', handleKeyDown);
    window.addEventListener('keyup', handleKeyUp);
    window.addEventListener('blur', handleWindowBlur);
    window.addEventListener('paste', handlePaste);
    return () => {
      window.removeEventListener('keydown', handleCaptureKeyDown, true);
      window.removeEventListener('keydown', handleKeyDown);
      window.removeEventListener('keyup', handleKeyUp);
      window.removeEventListener('blur', handleWindowBlur);
      window.removeEventListener('paste', handlePaste);
      if (useRuntimeStore.getState().spacePanning) {
        useRuntimeStore.getState().setSpacePanning(false);
      }
    };
  }, [getViewportCenter]);
}
