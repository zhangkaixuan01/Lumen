import { confirmVersionSelection, versionBaseline, mediaEdit } from './canvasHistory';
import { isSeedAudio15Model } from '@/config/models/names';
import { NODE_MODEL_LISTS, tryNormalizeNodeModel } from '@/config/models/normalization';
import { resolveSmartDefaultNodeModel } from '@/config/models/selection';
import { createCanvasNodeApi, updateCanvasNodeApi } from '@/lib/api';
import { SEED_AUDIO_1_5_MODEL_ID } from '@/lib/connectionValidator';
import { nodeSize } from '@/lib/flowGeometry';
import { findNonOverlappingPosition, placeUploadedNode } from '@/lib/viewportGeometry';
import { usePreferencesStore } from '@/store/usePreferencesStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import type { MediaNodeData } from '@/types/canvas';
import {
  parseAspectRatioValue,
  resolveNodeAspectRatioHint,
  resolveAspectAwareTargetDimensions,
} from './canvasMapping';
import { nodeVersionSwitchSeq, nodePatchQueue } from './canvasSession';
import { buildNewMediaNode, isUploadPatch } from './canvasNodeFactory';
import { type CanvasStoreState, type CanvasActionContext } from './canvasState';
import { stopStaleAudioForNode } from './canvasPlayback';

type Actions = Pick<CanvasStoreState,
  | 'addNode'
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
  return {
    addNode: (modality, position, initialPatch) => {
      if (!get().canEditActiveCanvas) return '';
      const existingNodes = get().nodes;
      const pos = position ?? {
        x: 240 + (existingNodes.length % 4) * 290,
        y: 160 + Math.floor(existingNodes.length / 4) * 270,
      };
      const placement = initialPatch && isUploadPatch(initialPatch)
        ? placeUploadedNode(pos, existingNodes, modality, initialPatch)
        : { position: pos, patch: initialPatch };
      const { node, apiPayload } = buildNewMediaNode(
        existingNodes, modality, placement.position, placement.patch,
      );
      const nodeId = node.id;

      set((state) => {
        state.nodes.push(node);
      });

      const canvasId = get().activeCanvasId;
      if (canvasId) {
        void enqueueNodeMutation(nodeId, () => createCanvasNodeApi(canvasId, apiPayload));
      }
      return nodeId;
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
      return get().addNode(
        target.data.modality,
        { x: target.position.x + 48, y: target.position.y + 48 },
        {
          ...target.data,
          timelineSpec: target.data.timelineSpec,
          title: `${target.data.title} (副本)`,
          locked: false,
        },
      );
    },

    splitVersionToNewNode: (nodeId, versionItem) => {
      if (!get().canEditActiveCanvas) return null;
      const target = get().nodes.find((n) => n.id === nodeId);
      if (!target || target.type !== 'mediaNode') return null;
      const verRec = versionItem as unknown as Record<string, unknown>;
      const normVersionModel = tryNormalizeNodeModel(target.data.modality, versionItem.model_id);
      const validModels = NODE_MODEL_LISTS[target.data.modality];
      const resolvedModel =
        normVersionModel &&
        (validModels.some((m) => m.id === normVersionModel) ||
          /^volcengine:ep-/i.test(normVersionModel))
          ? normVersionModel
          : target.data.model;
      const newId = get().addNode(
        target.data.modality,
        { x: target.position.x + 300, y: target.position.y + 40 },
        {
          modality: target.data.modality,
          title: `${target.data.title} · v${versionItem.version}`,
          executionMode: 'manual',
          prompt: versionItem.prompt,
          model: resolvedModel,
          output: {
            text: versionItem.text,
            url: versionItem.url,
            thumbnail_url: versionItem.thumbnail_url,
            mime_type: versionItem.mime_type,
            model_id: versionItem.model_id,
            ...(typeof versionItem.is_draft === 'boolean'
              ? { is_draft: versionItem.is_draft }
              : {}),
            resolution: versionItem.resolution,
            ...(verRec.seed !== undefined ? { seed: verRec.seed as number } : {}),
            ...(typeof verRec.vendor_task_id === 'string' && verRec.vendor_task_id
              ? { vendor_task_id: verRec.vendor_task_id }
              : {}),
            ...(typeof verRec.last_frame_url === 'string'
              ? { last_frame_url: verRec.last_frame_url }
              : {}),
            ...(typeof verRec.duration === 'number' ? { duration: verRec.duration } : {}),
            ...(typeof verRec.transcript === 'string' ? { transcript: verRec.transcript } : {}),
            ...(typeof verRec.track_type === 'string' && verRec.track_type
              ? { track_type: verRec.track_type }
              : {}),
            ...(typeof verRec.track_description === 'string' && verRec.track_description
              ? { track_description: verRec.track_description }
              : {}),
            ...(typeof verRec.dubbed_video_url === 'string' && verRec.dubbed_video_url
              ? { dubbed_video_url: verRec.dubbed_video_url }
              : {}),
            active_version: 1,
            versions: [{ ...versionItem, version: 1 }],
          } as MediaNodeData['output'],
        },
      );
      if (newId) {
        useRuntimeStore.getState().setNodeRuntime(newId, { status: 'done', progress: 100 });
      }
      return newId;
    },

    switchNodeActiveVersion: (nodeId, versionNumber) => {
      const canvasId = get().activeCanvasId;
      let didUpdate = false;
      let pickedPrompt: string | undefined;
      const prior = get().nodes.find((n) => n.id === nodeId);
      if (prior?.type !== 'mediaNode') return;
      set((state) => {
        const target = state.nodes.find((n) => n.id === nodeId);
        if (!target || target.type !== 'mediaNode') return;
        const versions = target.data.output?.versions ?? [];
        const picked = versions.find((v) => v.version === versionNumber);
        if (!picked) return;
        const pickedRec = picked as unknown as Record<string, unknown>;
        pickedPrompt = picked.prompt || undefined;
        const nextPrompt = pickedPrompt || target.data.prompt;
        target.data.prompt = nextPrompt;
        const prevOutRec = (target.data.output ?? {}) as Record<string, unknown>;
        const optStr = (val: unknown): string | null =>
          typeof val === 'string' && val ? val : null;
        const nextOutput: Record<string, unknown> = {
          ...prevOutRec,
          prompt: nextPrompt,
          text: picked.text ?? null,
          url: picked.url ?? null,
          thumbnail_url: optStr(picked.thumbnail_url),
          mime_type: picked.mime_type ?? null,
          model_id: picked.model_id ?? null,
          is_draft: Boolean(picked.is_draft),
          vendor_task_id: optStr(pickedRec.vendor_task_id),
          track_type: optStr(pickedRec.track_type),
          track_description: optStr(pickedRec.track_description),
          dubbed_video_url: optStr(pickedRec.dubbed_video_url),
          resolution: optStr(pickedRec.resolution),
          ratio: optStr(pickedRec.ratio),
          output_format: optStr(pickedRec.output_format),
          seed:
            pickedRec.seed !== undefined && pickedRec.seed !== null
              ? (pickedRec.seed as number)
              : null,
          last_frame_url: optStr(pickedRec.last_frame_url),
          duration: typeof pickedRec.duration === 'number' ? pickedRec.duration : null,
          transcript: typeof pickedRec.transcript === 'string' ? pickedRec.transcript : null,
          subtitle_srt: typeof pickedRec.subtitle_srt === 'string' ? pickedRec.subtitle_srt : null,
          subtitle_source_srt:
            typeof pickedRec.subtitle_source_srt === 'string'
              ? pickedRec.subtitle_source_srt
              : null,
          subtitle_text:
            typeof pickedRec.subtitle_text === 'string' ? pickedRec.subtitle_text : null,
          ...('object_key' in prevOutRec || 'object_key' in pickedRec
            ? { object_key: (pickedRec.object_key as string | null | undefined) ?? null }
            : {}),
          active_version: versionNumber,
          active_version_id: optStr(pickedRec.id) ?? null,
          versions,
        };
        target.data.output = nextOutput as MediaNodeData['output'];
        didUpdate = true;
      });
      if (!didUpdate) return;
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
            ...(pickedPrompt ? { config: { prompt: prior.data.prompt ?? '' } } : {}),
          },
        };
        const optimistic = committed.data.output;
        void enqueueNodeMutation(nodeId, async () => {
          // Resolve after the preceding selection finishes, using its own receipt.
          payload.expected.timeline_revision = versionBaseline(prior.data).timeline_revision;
          const updated = await updateCanvasNodeApi(canvasId, nodeId, payload);
          if (!updated) return;
          const spec = updated.config?.timeline_spec as Record<string, unknown> | undefined;
          confirmVersionSelection(optimistic, updated.output, Number(spec?.revision ?? 0));
          if (nodeVersionSwitchSeq.get(nodeId) !== switchSeq) return;
          runWithoutTemporalHistory(() => {
            if (
              get().activeCanvasId === canvasId &&
              nodeVersionSwitchSeq.get(nodeId) === switchSeq
            ) {
              get().upsertServerNodesAndEdges(
                [updated as unknown as Record<string, unknown>],
                [],
              );
            }
          });
        });
      }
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
        return enqueueNodeMutation(
          nodeId,
          () => updateCanvasNodeApi(canvasId, nodeId, payload),
          options,
        );
      }
      return persist ? (nodePatchQueue.get(nodeId) ?? Promise.resolve()) : Promise.resolve();
    },
  };
}
