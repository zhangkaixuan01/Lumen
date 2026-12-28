import { getAudioModelCapabilities } from '@/config/models/audio';
import { isSeedAudio15Model } from '@/config/models/names';
import { tryNormalizeNodeModel } from '@/config/models/normalization';
import { resolveDefaultModelForTier, resolveSmartDefaultNodeModel } from '@/config/models/selection';
import { createCanvasNodeApi } from '@/lib/api';
import { usePreferencesStore } from '@/store/usePreferencesStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import type { LumenMediaNode, LumenNode, MediaNodeData, NodeModality } from '@/types/canvas';
import {
  MODALITY_LABELS,
  resolveUniqueDefaultTitle,
  makeId,
  remapTimelineSpecNodeIds,
} from './canvasMapping';

export function hasUnloadedVersions(output: MediaNodeData['output']) {
  return Boolean(output?.versions_trimmed || (output?.versions_count ?? 0) > (output?.versions?.length ?? 0));
}

// A clipboard snapshot belongs to the source node. The new node has no
// server-side history beyond those entries, even on a different canvas.
export function copiedNodeOutput(output: MediaNodeData['output']) {
  if (!output || !hasUnloadedVersions(output)) return output;
  const versions = output.versions ?? [];
  return {
    ...output,
    versions_trimmed: false,
    versions_count: versions.length,
    versions_max_version: versions.reduce(
      (max, version) => Math.max(max, version.version ?? 0),
      output.active_version ?? 0,
    ),
  };
}

export function isUploadPatch(patch?: Partial<MediaNodeData>): boolean {
  return Boolean(
    patch?.params?.is_uploaded || patch?.params?.source === 'upload' ||
      patch?.output?.source === 'upload' || patch?.output?.is_uploaded,
  );
}

export function buildNewMediaNode(
  existingNodes: LumenNode[],
  modality: NodeModality,
  pos: { x: number; y: number },
  initialPatch?: Partial<MediaNodeData>,
  selected?: boolean,
): {
  node: LumenMediaNode;
  apiPayload: Parameters<typeof createCanvasNodeApi>[1];
} {
  const nodeId = makeId('nod');
  const rawTitle = initialPatch?.title || MODALITY_LABELS[modality];
  const title = resolveUniqueDefaultTitle(existingNodes, rawTitle);
  const pinColors =
    initialPatch?.pinColors ?? (initialPatch?.pinColor ? [initialPatch.pinColor] : []);
  const isUploadedAsset = isUploadPatch(initialPatch);
  const pStatus = useRuntimeStore.getState().providerStatus;
  const mediaTier = usePreferencesStore.getState().mediaQualityTier;
  const explicitNormalizedModel = initialPatch?.model
    ? tryNormalizeNodeModel(modality, initialPatch.model)
    : undefined;
  const defaultTierModel: string | undefined = isUploadedAsset
    ? explicitNormalizedModel
    : explicitNormalizedModel ??
      (pStatus?.loaded
        ? resolveSmartDefaultNodeModel(modality, pStatus, mediaTier)
        : resolveDefaultModelForTier(modality, mediaTier));
  const resolvedParams: Record<string, unknown> = {
    ...(initialPatch?.params ?? {}),
    ...(isUploadedAsset ? { is_uploaded: true, source: 'upload' } : {}),
  };
  if (!isUploadedAsset && !initialPatch?.output?.url && modality === 'audio' && !explicitNormalizedModel && defaultTierModel) {
    const audCaps = getAudioModelCapabilities(defaultTierModel);
    if (!audCaps.supportsMusic) {
      resolvedParams.purpose = 'voice';
    } else if (
      isSeedAudio15Model(defaultTierModel) &&
      !resolvedParams.purpose &&
      !resolvedParams.audio_task_type
    ) {
      resolvedParams.purpose = 'voice';
    }
  }
  const clonedTimelineSpec =
    modality === 'video' ? remapTimelineSpecNodeIds(initialPatch?.timelineSpec) : undefined;
  const normalizedOutput =
    isUploadedAsset && initialPatch?.output
      ? ({
          ...initialPatch.output,
          source: 'upload',
          is_uploaded: true,
        } as MediaNodeData['output'])
      : initialPatch?.output;
  const nodeData: MediaNodeData = {
    modality,
    title,
    executionMode: initialPatch?.executionMode ?? 'agent',
    prompt: initialPatch?.prompt ?? '',
    model: defaultTierModel,
    params: resolvedParams,
    pinColor: pinColors[0] ?? initialPatch?.pinColor ?? null,
    pinColors,
    cardColor: initialPatch?.cardColor ?? 'default',
    cardWidth: initialPatch?.cardWidth,
    cardHeight: initialPatch?.cardHeight,
    locked: initialPatch?.locked ?? false,
    created_at: initialPatch?.created_at ?? new Date().toISOString(),
    ...(clonedTimelineSpec ? { timelineSpec: clonedTimelineSpec } : {}),
    output: normalizedOutput,
  };
  const node: LumenMediaNode = {
    id: nodeId,
    type: 'mediaNode',
    position: pos,
    ...(selected !== undefined ? { selected } : {}),
    draggable: Boolean(nodeData.locked) ? false : undefined,
    data: nodeData,
  };
  const apiPayload: Parameters<typeof createCanvasNodeApi>[1] = {
    id: nodeId,
    node_type: modality,
    title,
    status: normalizedOutput?.url || normalizedOutput?.text ? 'done' : 'idle',
    execution_mode: nodeData.executionMode,
    position_x: pos.x,
    position_y: pos.y,
    ...(nodeData.cardWidth ? { width: nodeData.cardWidth } : {}),
    ...(nodeData.cardHeight ? { height: nodeData.cardHeight } : {}),
    config: {
      prompt: nodeData.prompt,
      ...(nodeData.model ? { model: nodeData.model } : {}),
      params: nodeData.params,
      pin_color: nodeData.pinColor,
      pin_colors: nodeData.pinColors,
      card_color: nodeData.cardColor,
      locked: nodeData.locked,
      ...(nodeData.timelineSpec ? { timeline_spec: nodeData.timelineSpec } : {}),
    },
    output: (nodeData.output as Record<string, unknown> | undefined) ?? {},
  };
  return { node, apiPayload };
}
