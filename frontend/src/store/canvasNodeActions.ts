import { fromAsset } from '@/lib/mediaFacts';
import { studioSourceKey } from '@/lib/mediaIdentity';
import { canEditMediaNode, splitVersionOutput, uniqueMediaVersion, versionOutput, versionSource } from '@/lib/mediaNodeRules';
import { confirmVersionSelection, versionBaseline, mediaEdit } from './canvasHistory';
import { isSeedAudio15Model } from '@/config/models/names';
import { NODE_MODEL_LISTS, tryNormalizeNodeModel } from '@/config/models/normalization';
import { resolveSmartDefaultNodeModel } from '@/config/models/selection';
import { createCanvasNodeApi, updateCanvasNodeApi } from '@/lib/api';
import { SEED_AUDIO_1_5_MODEL_ID } from '@/lib/connectionValidator';
import { nodeSize } from '@/lib/flowGeometry';
import { findNonOverlappingPosition, layoutMediaBatch, placeUploadedNode } from '@/lib/viewportGeometry';
import { usePreferencesStore } from '@/store/usePreferencesStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import type { MediaNodeData } from '@/types/canvas';
import {
  parseAspectRatioValue,
  resolveNodeAspectRatioHint,
  resolveAspectAwareTargetDimensions,
} from './canvasMapping';
import { getCanvasEpoch, nodeVersionSwitchSeq, nodePatchQueue } from './canvasSession';
import { buildNewMediaNode, copiedNodeOutput, hasUnloadedVersions, isUploadPatch } from './canvasNodeFactory';
import { type CanvasStoreState, type CanvasActionContext } from './canvasState';
import { stopStaleAudioForNode } from './canvasPlayback';

type Actions = Pick<CanvasStoreState,
  | 'addNode'
  | 'insertAssets'
  | 'branchDownstreamNode'
  | 'branchUpstreamNode'
  | 'fanInDownstreamNode'
  | 'updateGroupData'
  | 'duplicateNode'
  | 'splitVersionToNewNode'
  | 'switchNodeActiveVersion'
  | 'hasPendingNodeMutation'
  | 'updateNodeData'
>;

export function createCanvasNodeActions(context: CanvasActionContext): Actions {
  const {
    set,
    get,
    getHistory,
    runWithoutTemporalHistory,
    enqueueNodeMutation,
    connectBranch,
  } = context;
  function createNode(
    { selectCopy = false, timelineSplit }: {
      selectCopy?: boolean;
      timelineSplit?: Parameters<typeof createCanvasNodeApi>[1]['timeline_split'];
    },
    ...[modality, position, initialPatch, importNodeId]: Parameters<Actions['addNode']>
  ) {
    if (!get().canEditActiveCanvas) return '';
    const existingNodes = get().nodes;
    const pos = position ?? {
      x: 240 + (existingNodes.length % 4) * 290,
      y: 160 + Math.floor(existingNodes.length / 4) * 270,
    };
    const placement = initialPatch && (selectCopy || isUploadPatch(initialPatch))
      ? placeUploadedNode(pos, existingNodes, modality, initialPatch)
      : { position: pos, patch: initialPatch };
    const { node, apiPayload } = buildNewMediaNode(
      existingNodes, modality, placement.position, placement.patch, selectCopy || undefined,
    );
    if (importNodeId) {
      if (existingNodes.some(item => item.id === importNodeId)) return '';
      node.id = apiPayload.id = importNodeId;
    }
    const nodeId = node.id;

    set((state) => {
      if (selectCopy) {
        // The next keyboard action belongs to the duplicate, never its source
        // or the incident edges selected with it by React Flow.
        for (const original of state.nodes) if (original.selected) original.selected = false;
        for (const edge of state.edges) if (edge.selected) edge.selected = false;
      }
      state.nodes.push(node);
    });

    if (selectCopy && apiPayload.status === 'done') {
      useRuntimeStore.getState().setNodeRuntime(nodeId, { status: 'done', progress: 100 });
    }
    const canvasId = get().activeCanvasId;
    if (canvasId) {
      const epoch = getCanvasEpoch();
      void enqueueNodeMutation(nodeId, async () => {
        const saved = await createCanvasNodeApi(canvasId, { ...apiPayload, timeline_split: timelineSplit });
        if (!timelineSplit || getCanvasEpoch() !== epoch || get().activeCanvasId !== canvasId || saved.id !== nodeId) return;
        const spec = saved.config?.timeline_spec as Record<string, unknown> | undefined;
        const live = get().nodes.find(n => n.id === nodeId);
        if (!spec || live?.type !== 'mediaNode' || live.data.timelineSpec || live.data.output !== node.data.output) return;
        // The full snapshot stays on the server until creation. Merge only
        // the missing draft so a concurrent local title or position survives.
        runWithoutTemporalHistory(() => set(state => {
          const copy = state.nodes.find(n => n.id === nodeId);
          if (copy?.type === 'mediaNode') copy.data.timelineSpec = spec;
        }));
      });
    }
    return nodeId;
  }
  return {
    addNode: (...args) => createNode({}, ...args),

    insertAssets: (items, center) => {
      const { canEditActiveCanvas, activeCanvasId, nodes } = get();
      if (!canEditActiveCanvas || !items.length) return [];
      const pool = [...nodes];
      const batch = layoutMediaBatch(center, nodes, items.map(fromAsset)).map(({ modality, position, patch }) => {
        const created = buildNewMediaNode(pool, modality, position, patch);
        pool.push(created.node);
        return created;
      });
      set((state) => { state.nodes.push(...batch.map(({ node }) => node)); });
      for (const { node, apiPayload } of batch) {
        if (apiPayload.status === 'done') useRuntimeStore.getState().setNodeRuntime(node.id, { status: 'done', progress: 100 });
        if (activeCanvasId) void enqueueNodeMutation(node.id, () => createCanvasNodeApi(activeCanvasId, apiPayload));
      }
      return batch.map(({ node }) => node.id);
    },

    branchDownstreamNode: (sourceNodeId, modality, edgeMeta, extraPatch) => {
      if (!get().canEditActiveCanvas) return '';
      const curNodes = get().nodes;
      const src = curNodes.find((n) => n.id === sourceNodeId);
      const bibleDefaultRatio = get().canvasSettings.production_bible?.default_ratio ?? null;
      const explicitPatchRatio = parseAspectRatioValue(extraPatch?.params?.ratio);
      const aspectHint =
        explicitPatchRatio ?? resolveNodeAspectRatioHint(src, bibleDefaultRatio);
      const targetDims = resolveAspectAwareTargetDimensions(modality, aspectHint);
      const srcW = src ? nodeSize(src).width : 280;
      const rawPos = src
        ? { x: src.position.x + srcW + 64, y: src.position.y }
        : { x: 420, y: 200 };
      const pos = findNonOverlappingPosition(rawPos, curNodes, {
        w: targetDims.width,
        h: targetDims.height,
      });
      let initialPatch: Partial<MediaNodeData> | undefined;
      if (
        modality === 'video' &&
        src &&
        src.type === 'mediaNode' &&
        src.data.modality === 'image'
      ) {
        const imgUrl = src.data.output?.url || src.data.output?.thumbnail_url;
        initialPatch = {
          params: {
            video_mode: 'first_last',
            ...(imgUrl ? { first_frame_url: imgUrl } : {}),
          },
        };
      } else if (modality === 'audio' && src && src.type === 'mediaNode') {
        const pStatus = useRuntimeStore.getState().providerStatus;
        const mediaTier = usePreferencesStore.getState().mediaQualityTier;
        const hasDashKey = Boolean(
          pStatus?.dashscopeKeyEnabled ??
            pStatus?.dashscopeAudioEnabled ??
            pStatus?.dashscopeEnabled,
        );
        if (pStatus?.loaded) {
          if (src.data.modality === 'video' && !pStatus.arkEnabled) {
            useRuntimeStore
              .getState()
              .showToast('参考视频配音与视频翻配需先在设置中配置火山方舟 API Key', 'info');
            return '';
          }
          if (src.data.modality === 'image' && !pStatus.arkEnabled && !pStatus.speechEnabled) {
            useRuntimeStore
              .getState()
              .showToast('看图配乐需先在设置中配置火山方舟或豆包语音服务 API Key', 'info');
            return '';
          }
          if (src.data.modality === 'audio') {
            const reqTask = String(
              extraPatch?.params?.audio_task_type ?? extraPatch?.params?.purpose ?? '',
            )
              .trim()
              .toLowerCase();
            if (reqTask === 'separate' && !pStatus.arkEnabled) {
              useRuntimeStore
                .getState()
                .showToast('音频分轨需先在设置中配置火山方舟 API Key', 'info');
              return '';
            }
            if (
              reqTask !== 'separate' &&
              !pStatus.arkEnabled &&
              !pStatus.speechEnabled &&
              !hasDashKey &&
              !pStatus.volcengineIclEnabled
            ) {
              useRuntimeStore
                .getState()
                .showToast(
                  '参考音频音色克隆需先在设置中配置火山方舟、豆包语音或阿里云百炼 API Key',
                  'info',
                );
              return '';
            }
          }
        }
        if (src.data.modality === 'video') {
          const targetAudioModel =
            !pStatus?.loaded || pStatus.arkEnabled
              ? SEED_AUDIO_1_5_MODEL_ID
              : resolveSmartDefaultNodeModel('audio', pStatus, mediaTier);
          const extraPurpose = String(
            extraPatch?.params?.purpose ?? extraPatch?.params?.audio_task_type ?? '',
          )
            .trim()
            .toLowerCase();
          initialPatch = {
            model: targetAudioModel,
            params: {
              purpose: 'voice',
              audio_task_type: 'generate',
              ...(isSeedAudio15Model(targetAudioModel)
                ? { include_video: extraPurpose === 'dubbing' }
                : {}),
            },
          };
        } else if (src.data.modality === 'audio') {
          const cloneCapableModel =
            pStatus?.loaded && !pStatus.speechEnabled && !pStatus.arkEnabled && hasDashKey
              ? mediaTier === 'quality'
                ? 'dashscope:cosyvoice-v3-plus'
                : 'dashscope:cosyvoice-v3-flash'
              : pStatus?.loaded &&
                  !pStatus.speechEnabled &&
                  !pStatus.arkEnabled &&
                  !hasDashKey &&
                  pStatus.volcengineIclEnabled
                ? 'volcengine:seed-icl-2.0'
                : undefined;
          initialPatch = {
            ...(cloneCapableModel ? { model: cloneCapableModel } : {}),
            params: { purpose: 'voice' },
          };
        } else if (src.data.modality === 'image') {
          initialPatch = { params: { purpose: 'music' } };
        }
      }
      if (extraPatch) {
        initialPatch = {
          ...initialPatch,
          ...extraPatch,
          params: {
            ...(initialPatch?.params ?? {}),
            ...(extraPatch.params ?? {}),
          },
        };
      }
      const newNodeId = get().addNode(modality, pos, initialPatch);
      connectBranch(() => {
        get().onConnect(
          {
            source: sourceNodeId,
            target: newNodeId,
            sourceHandle: null,
            targetHandle: null,
          },
          edgeMeta,
        );
      });
      return newNodeId;
    },

    branchUpstreamNode: (targetNodeId, modality) => {
      if (!get().canEditActiveCanvas) return '';
      const curNodes = get().nodes;
      const tgt = curNodes.find((n) => n.id === targetNodeId);
      const bibleDefaultRatio = get().canvasSettings.production_bible?.default_ratio ?? null;
      const aspectHint = resolveNodeAspectRatioHint(tgt, bibleDefaultRatio);
      const targetDims = resolveAspectAwareTargetDimensions(modality, aspectHint);
      const newW = targetDims.width;
      const rawPos = tgt
        ? { x: tgt.position.x - newW - 64, y: tgt.position.y }
        : { x: 120, y: 200 };
      const pos = findNonOverlappingPosition(rawPos, curNodes, {
        w: targetDims.width,
        h: targetDims.height,
      });
      const newNodeId = get().addNode(modality, pos);
      connectBranch(() => {
        get().onConnect({
          source: newNodeId,
          target: targetNodeId,
          sourceHandle: null,
          targetHandle: null,
        });
      });
      return newNodeId;
    },

    fanInDownstreamNode: (sourceNodeIds, modality) => {
      if (!get().canEditActiveCanvas) return '';
      const sources = get().nodes.filter((n) => sourceNodeIds.includes(n.id));
      const maxX = sources.length > 0 ? Math.max(...sources.map((s) => s.position.x)) : 260;
      const avgY =
        sources.length > 0
          ? sources.reduce((acc, s) => acc + s.position.y, 0) / sources.length
          : 200;
      const newNodeId = get().addNode(modality, { x: maxX + 330, y: avgY });
      connectBranch(() => {
        for (const sid of sourceNodeIds) {
          get().onConnect({
            source: sid,
            target: newNodeId,
            sourceHandle: null,
            targetHandle: null,
          });
        }
      });
      return newNodeId;
    },

    updateGroupData: (nodeId, patch) => {
      if (!get().canEditActiveCanvas) return;
      const previous = get().nodes.find((node) => node.id === nodeId);
      if (previous?.type !== 'groupNode') return;
      let snapshot: { title: string; color: string; memberNodeIds: string[] } | null = null;
      set((state) => {
        const target = state.nodes.find((n) => n.id === nodeId);
        if (target && target.type === 'groupNode') {
          target.data = { ...target.data, ...patch };
          snapshot = {
            title: target.data.title || '新建组',
            color: target.data.color ?? 'slate',
            memberNodeIds: [...(target.data.memberNodeIds ?? [])],
          };
        }
      });
      const canvasId = get().activeCanvasId;
      if (canvasId && snapshot) {
        const snap: { title: string; color: string; memberNodeIds: string[] } = snapshot;
        void enqueueNodeMutation(nodeId, () =>
          updateCanvasNodeApi(canvasId, nodeId, {
            ...('title' in patch ? { title: snap.title } : {}),
            expected: {
              ...('title' in patch ? { title: previous.data.title } : {}),
              config: {
                ...('color' in patch ? { group_color: previous.data.color ?? 'slate' } : {}),
                ...('memberNodeIds' in patch ? { member_node_ids: previous.data.memberNodeIds ?? [] } : {}),
              },
            },
            config: {
              ...('color' in patch ? { group_color: snap.color } : {}),
              ...('memberNodeIds' in patch ? { member_node_ids: snap.memberNodeIds } : {}),
            },
          }),
        );
      }
    },

    duplicateNode: (nodeId) => {
      if (!get().canEditActiveCanvas) return null;
      const target = get().nodes.find((n) => n.id === nodeId);
      if (!target || target.type !== 'mediaNode') return null;
      if (hasUnloadedVersions(target.data.output)) {
        useRuntimeStore.getState().showToast(
          '副本仅包含已加载的版本。要保留完整历史，请在原节点加载版本列表后重新创建副本。',
          'warning',
        );
      }
      return createNode(
        { selectCopy: true },
        target.data.modality,
        { x: target.position.x + nodeSize(target).width + 56, y: target.position.y },
        {
          ...target.data,
          created_at: undefined,
          output: copiedNodeOutput(target.data.output),
          timelineSpec: target.data.timelineSpec,
          title: target.data.title.endsWith(' (副本)') ? target.data.title : target.data.title + ' (副本)',
          locked: false,
        },
      );
    },

    splitVersionToNewNode: (nodeId, requested) => {
      if (!get().canEditActiveCanvas) return null;
      const target = get().nodes.find((n) => n.id === nodeId);
      if (!target || target.type !== 'mediaNode') return null;
      const versionItem = uniqueMediaVersion(target.data.output, requested.version);
      if (!versionItem || versionItem.text !== requested.text || versionItem.prompt !== requested.prompt ||
          versionItem.has_timeline_spec !== requested.has_timeline_spec ||
          versionItem.rendered_revision !== requested.rendered_revision ||
          studioSourceKey(versionOutput(versionItem)) !== studioSourceKey(versionOutput(requested))) {
        useRuntimeStore.getState().showToast('版本已变化，请重新选择要另存的版本', 'warning');
        return null;
      }
      const normVersionModel = tryNormalizeNodeModel(target.data.modality, versionItem.model_id);
      const validModels = NODE_MODEL_LISTS[target.data.modality];
      const resolvedModel =
        normVersionModel &&
        (validModels.some((m) => m.id === normVersionModel) ||
          /^volcengine:ep-/i.test(normVersionModel))
          ? normVersionModel
          : target.data.model;
      const suffix = ` · v${versionItem.version}`;
      const placement = placeUploadedNode(
        { x: target.position.x + nodeSize(target).width + 56, y: target.position.y },
        get().nodes, target.data.modality, {
          modality: target.data.modality,
          title: Array.from(target.data.title).slice(0, 200 - suffix.length).join('') + suffix,
          executionMode: 'manual',
          prompt: versionItem.prompt,
          model: resolvedModel,
          output: splitVersionOutput(target.id, versionItem),
        },
      );
      const timelineSplit = target.data.modality === 'video' && versionItem.has_timeline_spec
        ? { node_id: nodeId, version: versionItem.version, version_id: versionItem.id || undefined,
            rendered_revision: versionItem.rendered_revision }
        : undefined;
      const newId = createNode({ timelineSplit }, target.data.modality, placement.position, placement.patch);
      if (newId) {
        useRuntimeStore.getState().setNodeRuntime(newId, { status: 'done', progress: 100 });
      }
      return newId;
    },

    switchNodeActiveVersion: async (nodeId, versionNumber) => {
      const { activeCanvasId: canvasId, canEditActiveCanvas, nodes } = get();
      const prior = nodes.find((n) => n.id === nodeId);
      if (prior?.type !== 'mediaNode' || !canEditMediaNode(
        canEditActiveCanvas, prior.data.locked, useRuntimeStore.getState().nodeRuntime[nodeId]?.lockedByAgent,
      )) return false;
      const picked = uniqueMediaVersion(prior.data.output, versionNumber);
      if (!picked || prior.data.output?.active_version === versionNumber) return false;
      const pickedPrompt = picked.prompt || undefined;
      const source = versionSource(picked);
      set((state) => {
        const target = state.nodes.find((n) => n.id === nodeId);
        if (target?.type !== 'mediaNode') return;
        if (pickedPrompt) target.data.prompt = pickedPrompt;
        target.data.output = versionOutput(picked, prior.data.output);
        if (source && target.data.modality !== 'text') {
          const params = { ...target.data.params };
          if (source === 'upload') {
            params.is_uploaded = true;
            params.source = 'upload';
            delete params.draft_task_id;
          } else {
            delete params.is_uploaded;
            delete params.source;
          }
          target.data.params = params;
        }
      });
      const switchSeq = (nodeVersionSwitchSeq.get(nodeId) ?? 0) + 1;
      nodeVersionSwitchSeq.set(nodeId, switchSeq);
      const committed = get().nodes.find((n) => n.id === nodeId);
      if (committed?.type === 'mediaNode') {
        stopStaleAudioForNode(nodeId, committed.data.output?.url);
      }
      if (
        get().canEditActiveCanvas &&
        canvasId &&
        committed &&
        committed.type === 'mediaNode' &&
        committed.data.output
      ) {
        const d = committed.data;
        const payload = {
          ...(pickedPrompt ? { config: { prompt: pickedPrompt } } : {}),
          output: {
            active_version: versionNumber,
            active_version_id: d.output?.active_version_id ?? null,
          },
          expected: {
            ...versionBaseline(prior.data),
            config: { locked: false, ...(pickedPrompt ? { prompt: prior.data.prompt ?? '' } : {}) },
          },
        };
        const optimistic = committed.data.output;
        const epoch = getCanvasEpoch();
        let confirmed = false;
        await enqueueNodeMutation(nodeId, async () => {
          if (get().activeCanvasId !== canvasId || getCanvasEpoch() !== epoch) return;
          const live = get().nodes.find((n) => n.id === nodeId);
          if (live?.type !== 'mediaNode' || !canEditMediaNode(
            get().canEditActiveCanvas, live.data.locked, useRuntimeStore.getState().nodeRuntime[nodeId]?.lockedByAgent,
          )) throw new Error('节点已锁定或不可用，请重新核对版本');
          // Resolve after the preceding selection finishes, using its own receipt.
          payload.expected.timeline_revision = versionBaseline(prior.data).timeline_revision;
          const updated = await updateCanvasNodeApi(canvasId, nodeId, payload);
          if (!updated) return;
          const spec = updated.config?.timeline_spec as Record<string, unknown> | undefined;
          confirmVersionSelection(optimistic, updated.output, Number(spec?.revision ?? 0));
          if (getCanvasEpoch() !== epoch || nodeVersionSwitchSeq.get(nodeId) !== switchSeq) return;
          runWithoutTemporalHistory(() => {
            if (
              get().activeCanvasId === canvasId &&
              nodeVersionSwitchSeq.get(nodeId) === switchSeq
            ) {
              confirmed = true;
              get().upsertServerNodesAndEdges(
                [updated as unknown as Record<string, unknown>],
                [],
              );
            }
          });
        });
        // A rejected write may race with a new edit. Roll back only the parts
        // of this exact optimistic selection still visible on the same canvas.
        if (!confirmed && getCanvasEpoch() === epoch && get().activeCanvasId === canvasId &&
            nodeVersionSwitchSeq.get(nodeId) === switchSeq) {
          const live = get().nodes.find((n) => n.id === nodeId);
          if (live?.type === 'mediaNode' && live.data.output === optimistic) {
            runWithoutTemporalHistory(() => set((state) => {
              const target = state.nodes.find((n) => n.id === nodeId);
              if (target?.type !== 'mediaNode') return;
              target.data.output = prior.data.output;
              if (live.data.prompt === d.prompt) target.data.prompt = prior.data.prompt;
              if (live.data.params === d.params) target.data.params = prior.data.params;
            }));
          }
        }
        return confirmed;
      }
      return !canvasId;
    },

    hasPendingNodeMutation: (nodeId) => nodePatchQueue.has(nodeId),

    updateNodeData: (nodeId, patch, persist = true, options) => {
      if (persist && !get().canEditActiveCanvas) {
        return Promise.resolve();
      }
      const previous = get().nodes.find((n) => n.id === nodeId);
      let didUpdate = false;
      const applyUpdate = () => {
        set((state) => {
          const target = state.nodes.find((n) => n.id === nodeId);
          if (target && target.type === 'mediaNode') {
            const nextPatch = { ...patch };
            if ('pinColors' in nextPatch && Array.isArray(nextPatch.pinColors)) {
              nextPatch.pinColor = nextPatch.pinColors[0] ?? null;
            } else if ('pinColor' in nextPatch && !('pinColors' in nextPatch)) {
              nextPatch.pinColors = nextPatch.pinColor ? [nextPatch.pinColor] : [];
            }
            target.data = { ...target.data, ...nextPatch };
            if ('locked' in nextPatch) {
              target.draggable = Boolean(target.data.locked) ? false : undefined;
            }
            didUpdate = true;
          }
        });
      };
      if (!persist) {
        const temporal = getHistory();
        const wasTracking = temporal.isTracking;
        if (wasTracking) temporal.pause();
        try {
          applyUpdate();
        } finally {
          if (wasTracking) temporal.resume();
        }
      } else {
        applyUpdate();
      }
      const canvasId = get().activeCanvasId;
      const committed = didUpdate ? get().nodes.find((n) => n.id === nodeId) : undefined;
      if (didUpdate && 'output' in patch && committed?.type === 'mediaNode') {
        nodeVersionSwitchSeq.set(nodeId, (nodeVersionSwitchSeq.get(nodeId) ?? 0) + 1);
        stopStaleAudioForNode(nodeId, committed.data.output?.url);
      }
      if (persist && canvasId && committed && committed.type === 'mediaNode') {
        if (previous?.type !== 'mediaNode') return Promise.resolve();
        const payload = mediaEdit(committed.data, previous.data, patch);
        const output = patch.output && committed.data.output;
        const last = output?.versions?.at(-1);
        if (!output || last?.source !== 'upload' ||
            last.version !== output.active_version || output.active_version === previous.data.output?.active_version) {
          return enqueueNodeMutation(nodeId, () => updateCanvasNodeApi(canvasId, nodeId, payload), options);
        }
        const epoch = getCanvasEpoch();
        const seq = nodeVersionSwitchSeq.get(nodeId);
        return enqueueNodeMutation(nodeId, async () => {
          // Append only this file. Echoing the displayed history could restore
          // expired entries or overwrite edits to older versions.
          const updated = await updateCanvasNodeApi(canvasId, nodeId, {
            ...payload,
            output: { ...output, versions: [last] },
            expected: {
              ...payload.expected,
              ...versionBaseline(previous.data),
              ...(previous.data.modality === 'text' ? { output_text: previous.data.output?.text ?? '' } : {}),
              config: { ...(payload.expected?.config as object), locked: false },
            },
          });
          if (!updated?.output || getCanvasEpoch() !== epoch || get().activeCanvasId !== canvasId) return;
          const spec = updated.config?.timeline_spec as Record<string, unknown> | undefined;
          confirmVersionSelection(output, updated.output, Number(spec?.revision ?? 0));
          const live = get().nodes.find((node) => node.id === nodeId);
          if (live?.type !== 'mediaNode' || live.data.output !== output || nodeVersionSwitchSeq.get(nodeId) !== seq) return;
          // The server may renumber a collision or evict history. Preserve
          // independent optimistic title, prompt and geometry edits.
          runWithoutTemporalHistory(() => set((state) => {
            const target = state.nodes.find((node) => node.id === nodeId);
            if (target?.type === 'mediaNode') target.data.output = updated.output;
          }));
        }, options);
      }
      return persist ? (nodePatchQueue.get(nodeId) ?? Promise.resolve()) : Promise.resolve();
    },
  };
}
