import { resolveCanonicalNodeModel } from '@/config/models';
import type {
  EdgeSlotType,
  LumenEdge,
  LumenMediaNode,
  LumenNode,
  NodeModality,
  NodeStatus,
} from '@/types/canvas';

const UPLOAD_PROMPT_RE = /^(本地上传|拖入上传|粘贴上传|上传素材):/;

export const MAX_IMAGE_REFS_FOR_IMAGE = 10;
export const MAX_IMAGE_REFS_FOR_TEXT = 10;
export const MAX_VIDEO_REFS_FOR_TEXT = 3;
export const MAX_AUDIO_REFS_FOR_TEXT = 3;
export const MAX_IMAGE_REFS_FOR_VIDEO_OMNI = 6;
export const MAX_AUDIO_REFS_FOR_VIDEO_OMNI = 2;
export const MAX_VIDEO_REFS_FOR_VIDEO_OMNI = 1;
export const MAX_AUDIO_REFS_FOR_AUDIO_CLONE = 3;

export type EdgeSlotKind = EdgeSlotType;

const VALID_EDGE_SLOTS = new Set<string>([
  'first_frame',
  'last_frame',
  'reference',
  'audio_drive',
  'video_ref',
]);

export function asEdgeSlotKind(raw: unknown): EdgeSlotKind | undefined {
  return typeof raw === 'string' && VALID_EDGE_SLOTS.has(raw)
    ? (raw as EdgeSlotKind)
    : undefined;
}

export interface ConnectionValidationResult {
  ok: boolean;
  reason?: string;
  resolvedSlot?: EdgeSlotKind;
  targetModelPatch?: string;
  targetParamsPatch?: Record<string, unknown>;
  reSlotEdgeIdsToReference?: string[];
  reSlotEdgeIdsToVideoRef?: string[];
  adaptationNotice?: string;
}

export function isUploadedStaticMediaNode(node: LumenNode | undefined | null): boolean {
  if (!node || node.type !== 'mediaNode') return false;
  const mod = node.data.modality;
  if (mod !== 'image' && mod !== 'video' && mod !== 'audio') return false;
  const out = node.data.output;
  const hasMedia = Boolean(out?.url || out?.thumbnail_url);
  if (!hasMedia) return false;
  if (Boolean(node.data.params?.is_uploaded)) return true;
  const versions = out?.versions ?? [];
  const activeVer = out?.active_version ?? versions.length;
  const activeItem =
    versions.find((v) => v.version === activeVer) ?? versions[versions.length - 1];
  return Boolean(activeItem?.prompt && UPLOAD_PROMPT_RE.test(activeItem.prompt.trim()));
}

export function resolveEffectiveVideoModeForValidation(
  target: LumenMediaNode,
  incomingEdges: { edge: LumenEdge; sourceNode: LumenMediaNode }[],
): 'first_last' | 'reference' {
  const params = target.data.params;
  const rawMode = params?.video_mode;
  if (rawMode === 'first_last') return 'first_last';
  if (rawMode === 'reference' || rawMode === 'edit' || rawMode === 'extend') return 'reference';
  const hasParamFrameUrl =
    (typeof params?.first_frame_url === 'string' && Boolean(params.first_frame_url)) ||
    (typeof params?.last_frame_url === 'string' && Boolean(params.last_frame_url));
  const hasSlottedKeyframe = incomingEdges.some(
    ({ edge, sourceNode }) =>
      (sourceNode.data.modality === 'image' || sourceNode.data.modality === 'video') &&
      (edge.data?.slot === 'first_frame' || edge.data?.slot === 'last_frame'),
  );
  if (hasParamFrameUrl || hasSlottedKeyframe) return 'first_last';
  return 'reference';
}

export function resolveEffectiveAudioPurposeForValidation(
  target: LumenMediaNode,
): 'music' | 'voice' | 'sfx' {
  const params = target.data.params;
  const rawP = String(params?.purpose ?? '').trim().toLowerCase();
  if (
    rawP === 'voice' ||
    rawP === 'tts' ||
    rawP === 'speech' ||
    rawP === 'narration' ||
    rawP === 'dialogue'
  ) {
    return 'voice';
  }
  if (rawP === 'sfx') return 'sfx';
  if (rawP === 'music') return 'music';
  const hasVoiceOrSub = Boolean(
    params?.voice_id || params?.voice_type || params?.speaker || params?.subtitles,
  );
  return hasVoiceOrSub ? 'voice' : 'music';
}

export function wouldCreateDirectedCycle(
  sourceId: string,
  targetId: string,
  edges: readonly LumenEdge[],
  excludeEdgeId?: string,
): boolean {
  if (sourceId === targetId) return true;
  const adj = new Map<string, string[]>();
  for (const e of edges) {
    if (excludeEdgeId && e.id === excludeEdgeId) continue;
    const list = adj.get(e.source);
    if (list) list.push(e.target);
    else adj.set(e.source, [e.target]);
  }
  const visited = new Set<string>([targetId]);
  const queue: string[] = [targetId];
  let head = 0;
  while (head < queue.length) {
    const cur = queue[head++]!;
    const nexts = adj.get(cur);
    if (!nexts) continue;
    for (const nxt of nexts) {
      if (nxt === sourceId) return true;
      if (!visited.has(nxt)) {
        visited.add(nxt);
        queue.push(nxt);
      }
    }
  }
  return false;
}

function isDeepSeekOnlyTextModel(rawModel: unknown): boolean {
  const spec = resolveCanonicalNodeModel('text', rawModel).toLowerCase();
  return spec.startsWith('deepseek:') || spec.includes('deepseek-v3');
}

function isTextOnlyNonVisionModel(rawModel: unknown): boolean {
  const spec = resolveCanonicalNodeModel('text', rawModel).toLowerCase();
  return spec.includes('deepseek-v4') || spec.includes('deepseek-v3');
}

export function validateCanvasConnection(opts: {
  sourceId: string;
  targetId: string;
  nodes: readonly LumenNode[];
  edges: readonly LumenEdge[];
  requestedSlot?: EdgeSlotKind;
  excludeEdgeId?: string;
  nodeRuntimeById?: Record<string, { status?: NodeStatus } | undefined>;
}): ConnectionValidationResult {
  const {
    sourceId,
    targetId,
    nodes,
    edges,
    requestedSlot,
    excludeEdgeId,
    nodeRuntimeById,
  } = opts;

  if (!sourceId || !targetId) {
    return { ok: false, reason: '连线节点不存在' };
  }
  if (sourceId === targetId) {
    return { ok: false, reason: '禁止节点连接自身' };
  }

  const nodeMap = new Map<string, LumenNode>();
  for (const n of nodes) {
    if (!n.hidden) nodeMap.set(n.id, n);
  }
  const sourceNode = nodeMap.get(sourceId);
  const targetNode = nodeMap.get(targetId);

  if (!sourceNode || !targetNode) {
    return { ok: false, reason: '连线节点不存在' };
  }
  if (sourceNode.type !== 'mediaNode' || targetNode.type !== 'mediaNode') {
    return { ok: false, reason: '分组容器不参与节点连线' };
  }

  if (targetNode.data.locked) {
    return { ok: false, reason: '目标节点已锁定，请解锁后再修改输入连线' };
  }

  const targetStatus = nodeRuntimeById?.[targetId]?.status;
  if (targetStatus === 'generating') {
    return { ok: false, reason: '目标节点正在生成中，请等待完成后再修改输入连线' };
  }

  if (isUploadedStaticMediaNode(targetNode)) {
    return {
      ok: false,
      reason: '本地上传素材仅可作为输出参考源，不支持接入上游输入',
    };
  }

  for (const e of edges) {
    if (excludeEdgeId && e.id === excludeEdgeId) continue;
    if (e.source === sourceId && e.target === targetId) {
      return { ok: false, reason: '两节点之间已存在连线（点击连线标签可切换槽位）' };
    }
  }

  if (wouldCreateDirectedCycle(sourceId, targetId, edges, excludeEdgeId)) {
    return { ok: false, reason: '无法连接：会形成循环依赖（环路）' };
  }

  const incoming: { edge: LumenEdge; sourceNode: LumenMediaNode }[] = [];
  let excludedOldSlotOnTarget: EdgeSlotKind | undefined;
  for (const e of edges) {
    if (excludeEdgeId && e.id === excludeEdgeId) {
      if (e.target === targetId) {
        excludedOldSlotOnTarget = asEdgeSlotKind(e.data?.slot);
      }
      continue;
    }
    if (e.target !== targetId) continue;
    const sn = nodeMap.get(e.source);
    if (sn && sn.type === 'mediaNode') {
      incoming.push({ edge: e, sourceNode: sn });
    }
  }

  const srcMod: NodeModality = sourceNode.data.modality;
  const dstMod: NodeModality = targetNode.data.modality;

  // 1. Target = TEXT (Option B: All 4 modalities supported; auto-switch DeepSeek -> Doubao Seed 2.1 Pro)
  if (dstMod === 'text') {
    if (
      requestedSlot === 'first_frame' ||
      requestedSlot === 'last_frame' ||
      requestedSlot === 'audio_drive'
    ) {
      return { ok: false, reason: `文本节点不支持 ${requestedSlot} 槽位` };
    }
    if (srcMod === 'text') {
      return { ok: true, resolvedSlot: requestedSlot };
    }
    if (srcMod === 'image') {
      const imgCnt = incoming.filter((i) => i.sourceNode.data.modality === 'image').length;
      if (imgCnt >= MAX_IMAGE_REFS_FOR_TEXT) {
        return {
          ok: false,
          reason: `文本节点最多支持接入 ${MAX_IMAGE_REFS_FOR_TEXT} 张参考图片`,
        };
      }
      const needsVisionSwitch = isTextOnlyNonVisionModel(targetNode.data.model);
      return {
        ok: true,
        resolvedSlot: requestedSlot ?? 'reference',
        ...(needsVisionSwitch
          ? {
              targetModelPatch: 'volcengine:doubao-seed-2-1-pro-260915',
              adaptationNotice:
                '已自动将文本节点切换为 Doubao Seed 2.1 Pro 以支持图像多模态理解',
            }
          : {}),
      };
    }
    if (srcMod === 'video') {
      const vidCnt = incoming.filter((i) => i.sourceNode.data.modality === 'video').length;
      if (vidCnt >= MAX_VIDEO_REFS_FOR_TEXT) {
        return {
          ok: false,
          reason: `文本节点最多支持接入 ${MAX_VIDEO_REFS_FOR_TEXT} 段参考视频`,
        };
      }
      const needsVlmSwitch = isDeepSeekOnlyTextModel(targetNode.data.model);
      return {
        ok: true,
        resolvedSlot: requestedSlot ?? 'video_ref',
        ...(needsVlmSwitch
          ? {
              targetModelPatch: 'volcengine:doubao-seed-2-1-pro-260915',
              adaptationNotice:
                '已自动将文本节点切换为 Doubao Seed 2.1 Pro 以支持视频多模态理解',
            }
          : {}),
      };
    }
    if (srcMod === 'audio') {
      const audCnt = incoming.filter((i) => i.sourceNode.data.modality === 'audio').length;
      if (audCnt >= MAX_AUDIO_REFS_FOR_TEXT) {
        return {
          ok: false,
          reason: `文本节点最多支持接入 ${MAX_AUDIO_REFS_FOR_TEXT} 段参考音频`,
        };
      }
      const needsVlmSwitch = isDeepSeekOnlyTextModel(targetNode.data.model);
      return {
        ok: true,
        resolvedSlot: requestedSlot ?? 'reference',
        ...(needsVlmSwitch
          ? {
              targetModelPatch: 'volcengine:doubao-seed-2-1-pro-260915',
              adaptationNotice:
                '已自动将文本节点切换为 Doubao Seed 2.1 Pro 以支持音频多模态理解',
            }
          : {}),
      };
    }
  }

  // 2. Target = IMAGE
  if (dstMod === 'image') {
    if (srcMod === 'video') {
      return {
        ok: false,
        reason: '图片节点不支持直接输入视频（可先在视频节点抽帧为图片后再连）',
      };
    }
    if (srcMod === 'audio') {
      return { ok: false, reason: '图片节点不支持接入音频输入' };
    }
    if (
      requestedSlot === 'first_frame' ||
      requestedSlot === 'last_frame' ||
      requestedSlot === 'audio_drive' ||
      requestedSlot === 'video_ref'
    ) {
      return { ok: false, reason: `图片节点不支持 ${requestedSlot} 槽位` };
    }
    if (srcMod === 'text') {
      return { ok: true };
    }
    const imgCnt = incoming.filter((i) => i.sourceNode.data.modality === 'image').length;
    if (imgCnt >= MAX_IMAGE_REFS_FOR_IMAGE) {
      return {
        ok: false,
        reason: `图片节点最多支持 ${MAX_IMAGE_REFS_FOR_IMAGE} 张参考图`,
      };
    }
    return { ok: true, resolvedSlot: requestedSlot ?? 'reference' };
  }

  // 3. Target = VIDEO (Option B: Smart `first_last -> reference` switch when < 2 frames bound!)
  if (dstMod === 'video') {
    if (srcMod === 'text') {
      if (
        requestedSlot === 'first_frame' ||
        requestedSlot === 'last_frame' ||
        requestedSlot === 'audio_drive' ||
        requestedSlot === 'video_ref'
      ) {
        return { ok: false, reason: '文本连线不能绑定为媒体槽位' };
      }
      return { ok: true };
    }

    const vidModel = resolveCanonicalNodeModel('video', targetNode.data.model);
    const isSeedance20 = vidModel.endsWith('doubao-seedance-2-0');
    const videoMode = resolveEffectiveVideoModeForValidation(targetNode, incoming);
    const tParams = targetNode.data.params ?? {};

    const frameCapableIncoming = incoming.filter(
      (i) =>
        i.sourceNode.data.modality === 'image' || i.sourceNode.data.modality === 'video',
    );
    const hasFfEdge = frameCapableIncoming.some((i) => i.edge.data?.slot === 'first_frame');
    const hasLfEdge = frameCapableIncoming.some((i) => i.edge.data?.slot === 'last_frame');
    const unslottedImgs = incoming.filter(
      (i) =>
        i.sourceNode.data.modality === 'image' &&
        !i.edge.data?.slot,
    );
    const paramFfValid =
      Boolean(typeof tParams.first_frame_url === 'string' && tParams.first_frame_url) &&
      excludedOldSlotOnTarget !== 'first_frame';
    const paramLfValid =
      Boolean(typeof tParams.last_frame_url === 'string' && tParams.last_frame_url) &&
      excludedOldSlotOnTarget !== 'last_frame';
    const effFfTaken =
      hasFfEdge ||
      (videoMode === 'first_last' && (paramFfValid || unslottedImgs.length >= 1));
    const effLfTaken =
      hasLfEdge ||
      (videoMode === 'first_last' &&
        (paramLfValid ||
          unslottedImgs.length >= 2 ||
          (hasFfEdge && unslottedImgs.length >= 1)));
    const hasBothFrames = Boolean(effFfTaken && effLfTaken);

    const withOldSlotCleanup = (
      resolvedSl: EdgeSlotKind | undefined,
      patch: Record<string, unknown> = {},
    ): Record<string, unknown> => {
      const merged = { ...patch };
      if (
        excludedOldSlotOnTarget === 'first_frame' &&
        resolvedSl !== 'first_frame' &&
        !('first_frame_url' in merged)
      ) {
        merged.first_frame_url = null;
      }
      if (
        excludedOldSlotOnTarget === 'last_frame' &&
        resolvedSl !== 'last_frame' &&
        !('last_frame_url' in merged)
      ) {
        merged.last_frame_url = null;
      }
      return merged;
    };

    if (srcMod === 'image') {
      if (requestedSlot === 'audio_drive' || requestedSlot === 'video_ref') {
        return { ok: false, reason: '图片连线不能绑定为音频或视频槽位' };
      }
      if (requestedSlot === 'first_frame' || requestedSlot === 'last_frame') {
        if (requestedSlot === 'first_frame' && hasFfEdge) {
          return { ok: false, reason: '该视频节点已绑定首帧连线（可在原连线上切换槽位）' };
        }
        if (requestedSlot === 'last_frame' && hasLfEdge) {
          return { ok: false, reason: '该视频节点已绑定尾帧连线（可在原连线上切换槽位）' };
        }
        const hasOmniAv = incoming.some(
          (i) =>
            i.sourceNode.data.modality === 'audio' ||
            (i.sourceNode.data.modality === 'video' && i.edge.data?.slot === 'video_ref'),
        );
        if (hasOmniAv) {
          return {
            ok: false,
            reason: '视频已接入音频/视频全能参考，无法与首尾帧混用（可切为参考图槽位）',
          };
        }
        const srcImgUrl =
          sourceNode.data.output?.url || sourceNode.data.output?.thumbnail_url || '';
        return {
          ok: true,
          resolvedSlot: requestedSlot,
          targetParamsPatch: withOldSlotCleanup(requestedSlot, {
            ...(videoMode !== 'first_last' ? { video_mode: 'first_last' } : {}),
            [requestedSlot === 'first_frame' ? 'first_frame_url' : 'last_frame_url']:
              srcImgUrl || null,
          }),
        };
      }

      if (requestedSlot === 'reference') {
        if (isSeedance20) {
          return {
            ok: false,
            reason: 'Seedance 2.0 仅支持首尾帧模式，不支持多图全能参考',
          };
        }
        const imgCnt = incoming.filter((i) => i.sourceNode.data.modality === 'image').length;
        if (imgCnt >= MAX_IMAGE_REFS_FOR_VIDEO_OMNI) {
          return {
            ok: false,
            reason: `全能参考视频最多支持 ${MAX_IMAGE_REFS_FOR_VIDEO_OMNI} 张参考图`,
          };
        }
        if (videoMode === 'first_last') {
          if (hasBothFrames) {
            return {
              ok: false,
              reason: '已同时绑定首帧与尾帧，无法混用参考图；请先切为全能参考模式',
            };
          }
          const reImgIds = frameCapableIncoming
            .filter(
              (i) =>
                i.sourceNode.data.modality === 'image' &&
                (!i.edge.data?.slot ||
                  i.edge.data?.slot === 'first_frame' ||
                  i.edge.data?.slot === 'last_frame'),
            )
            .map((i) => i.edge.id);
          const reVidIds = frameCapableIncoming
            .filter(
              (i) =>
                i.sourceNode.data.modality === 'video' &&
                (i.edge.data?.slot === 'first_frame' || i.edge.data?.slot === 'last_frame'),
            )
            .map((i) => i.edge.id);
          return {
            ok: true,
            resolvedSlot: 'reference',
            targetParamsPatch: {
              video_mode: 'reference',
              first_frame_url: null,
              last_frame_url: null,
            },
            reSlotEdgeIdsToReference: reImgIds,
            reSlotEdgeIdsToVideoRef: reVidIds,
            adaptationNotice: '已自动切换视频节点为「全能参考」模式',
          };
        }
        return {
          ok: true,
          resolvedSlot: 'reference',
          targetParamsPatch: withOldSlotCleanup('reference'),
        };
      }

      // Default auto-slot when dragging `Image -> Video`
      if (videoMode === 'first_last' || isSeedance20) {
        const srcUrl =
          sourceNode.data.output?.url || sourceNode.data.output?.thumbnail_url || '';
        if (!effFfTaken) {
          return {
            ok: true,
            resolvedSlot: 'first_frame',
            targetParamsPatch: withOldSlotCleanup('first_frame', {
              video_mode: 'first_last',
              first_frame_url: srcUrl || null,
            }),
          };
        }
        if (!effLfTaken) {
          return {
            ok: true,
            resolvedSlot: 'last_frame',
            targetParamsPatch: withOldSlotCleanup('last_frame', {
              video_mode: 'first_last',
              last_frame_url: srcUrl || null,
            }),
          };
        }
        if (isSeedance20) {
          return { ok: false, reason: 'Seedance 2.0 首尾帧已满（最多接入 2 张图片）' };
        }
        return {
          ok: false,
          reason: '首尾帧已满 2 张（首帧+尾帧）；如需多图参考请先切为「全能参考」模式',
        };
      }

      const imgCnt = incoming.filter((i) => i.sourceNode.data.modality === 'image').length;
      if (imgCnt >= MAX_IMAGE_REFS_FOR_VIDEO_OMNI) {
        return {
          ok: false,
          reason: `全能参考视频最多支持 ${MAX_IMAGE_REFS_FOR_VIDEO_OMNI} 张参考图`,
        };
      }
      return {
        ok: true,
        resolvedSlot: 'reference',
        targetParamsPatch: withOldSlotCleanup('reference'),
      };
    }

    if (srcMod === 'audio') {
      if (
        requestedSlot === 'first_frame' ||
        requestedSlot === 'last_frame' ||
        requestedSlot === 'video_ref'
      ) {
        return { ok: false, reason: '音频连线不能绑定为首尾帧或视频槽位' };
      }
      if (isSeedance20) {
        return {
          ok: false,
          reason: 'Seedance 2.0 仅支持首尾帧，不支持音频驱动；请先切为 Seedance 2.5',
        };
      }
      const audCnt = incoming.filter((i) => i.sourceNode.data.modality === 'audio').length;
      if (audCnt >= MAX_AUDIO_REFS_FOR_VIDEO_OMNI) {
        return {
          ok: false,
          reason: `视频节点最多支持接入 ${MAX_AUDIO_REFS_FOR_VIDEO_OMNI} 段参考音频`,
        };
      }
      if (videoMode === 'first_last') {
        if (hasBothFrames) {
          return {
            ok: false,
            reason: '已同时绑定首帧与尾帧，无法混用音频驱动；请先移除尾帧或手动切为全能参考模式',
          };
        }
        const reImgIds = frameCapableIncoming
          .filter(
            (i) =>
              i.sourceNode.data.modality === 'image' &&
              (!i.edge.data?.slot ||
                i.edge.data?.slot === 'first_frame' ||
                i.edge.data?.slot === 'last_frame'),
          )
          .map((i) => i.edge.id);
        const reVidIds = frameCapableIncoming
          .filter(
            (i) =>
              i.sourceNode.data.modality === 'video' &&
              (i.edge.data?.slot === 'first_frame' || i.edge.data?.slot === 'last_frame'),
          )
          .map((i) => i.edge.id);
        return {
          ok: true,
          resolvedSlot: 'audio_drive',
          targetParamsPatch: {
            video_mode: 'reference',
            first_frame_url: null,
            last_frame_url: null,
          },
          reSlotEdgeIdsToReference: reImgIds,
          reSlotEdgeIdsToVideoRef: reVidIds,
          adaptationNotice: '已自动将视频节点切为「全能参考」模式以启用音频驱动',
        };
      }
      return { ok: true, resolvedSlot: 'audio_drive' };
    }

    if (srcMod === 'video') {
      if (requestedSlot === 'audio_drive') {
        return { ok: false, reason: '视频连线不能绑定为音频槽位' };
      }
      if (requestedSlot === 'first_frame' || requestedSlot === 'last_frame') {
        if (requestedSlot === 'first_frame' && hasFfEdge) {
          return { ok: false, reason: '该视频节点已绑定首帧连线' };
        }
        if (requestedSlot === 'last_frame' && hasLfEdge) {
          return { ok: false, reason: '该视频节点已绑定尾帧连线' };
        }
        const hasOmniAv = incoming.some(
          (i) =>
            i.sourceNode.data.modality === 'audio' ||
            (i.sourceNode.data.modality === 'video' && i.edge.data?.slot === 'video_ref'),
        );
        if (hasOmniAv) {
          return {
            ok: false,
            reason: '视频已接入音频/视频全能参考，无法与首尾帧混用',
          };
        }
        return {
          ok: true,
          resolvedSlot: requestedSlot,
          targetParamsPatch: withOldSlotCleanup(
            requestedSlot,
            videoMode !== 'first_last' ? { video_mode: 'first_last' } : {},
          ),
        };
      }
      if (isSeedance20) {
        if (requestedSlot === 'video_ref') {
          return {
            ok: false,
            reason: 'Seedance 2.0 仅支持首尾帧接戏，不支持视频全能参考模式',
          };
        }
        if (!effFfTaken) {
          return {
            ok: true,
            resolvedSlot: 'first_frame',
            targetParamsPatch: { video_mode: 'first_last' },
            adaptationNotice: '已将上游视频尾帧绑定为当前镜头首帧',
          };
        }
        if (!effLfTaken) {
          return {
            ok: true,
            resolvedSlot: 'last_frame',
            targetParamsPatch: { video_mode: 'first_last' },
            adaptationNotice: '已将上游视频尾帧绑定为当前镜头尾帧',
          };
        }
        return {
          ok: false,
          reason: 'Seedance 2.0 不支持参考视频输入（首尾帧槽位也已占满）',
        };
      }
      const vidRefCnt = incoming.filter(
        (i) =>
          i.sourceNode.data.modality === 'video' &&
          i.edge.data?.slot !== 'first_frame' &&
          i.edge.data?.slot !== 'last_frame',
      ).length;
      if (vidRefCnt >= MAX_VIDEO_REFS_FOR_VIDEO_OMNI) {
        return {
          ok: false,
          reason: `视频节点最多支持接入 ${MAX_VIDEO_REFS_FOR_VIDEO_OMNI} 段参考视频`,
        };
      }
      if (videoMode === 'first_last') {
        if (hasBothFrames) {
          return {
            ok: false,
            reason: '已同时绑定首帧与尾帧，无法混用参考视频；请先移除尾帧或手动切为全能参考模式',
          };
        }
        const reImgIds = frameCapableIncoming
          .filter(
            (i) =>
              i.sourceNode.data.modality === 'image' &&
              (!i.edge.data?.slot ||
                i.edge.data?.slot === 'first_frame' ||
                i.edge.data?.slot === 'last_frame'),
          )
          .map((i) => i.edge.id);
        const reVidIds = frameCapableIncoming
          .filter(
            (i) =>
              i.sourceNode.data.modality === 'video' &&
              (i.edge.data?.slot === 'first_frame' || i.edge.data?.slot === 'last_frame'),
          )
          .map((i) => i.edge.id);
        return {
          ok: true,
          resolvedSlot: 'video_ref',
          targetParamsPatch: {
            video_mode: 'reference',
            first_frame_url: null,
            last_frame_url: null,
          },
          reSlotEdgeIdsToReference: reImgIds,
          reSlotEdgeIdsToVideoRef: reVidIds,
          adaptationNotice: '已自动将视频节点切为「全能参考」模式以接入参考视频',
        };
      }
      return {
        ok: true,
        resolvedSlot: 'video_ref',
        targetParamsPatch: withOldSlotCleanup('video_ref'),
      };
    }
  }

  // 4. Target = AUDIO
  if (dstMod === 'audio') {
    if (srcMod === 'video') {
      return { ok: false, reason: '音频节点不支持直接输入视频' };
    }
    if (
      requestedSlot === 'first_frame' ||
      requestedSlot === 'last_frame' ||
      requestedSlot === 'audio_drive' ||
      requestedSlot === 'video_ref'
    ) {
      return { ok: false, reason: `音频节点不支持 ${requestedSlot} 槽位` };
    }
    if (srcMod === 'text') {
      return { ok: true };
    }

    const purpose = resolveEffectiveAudioPurposeForValidation(targetNode);
    const existingImgCnt = incoming.filter((i) => i.sourceNode.data.modality === 'image').length;
    const existingAudCnt = incoming.filter((i) => i.sourceNode.data.modality === 'audio').length;

    if (srcMod === 'image') {
      if (existingAudCnt > 0) {
        return { ok: false, reason: '音频节点已接入参考音频，不能同时混用参考图片' };
      }
      if (purpose === 'voice') {
        return {
          ok: false,
          reason: '语音配音模式不支持接入图片（看图配乐请先将用途切为「音乐」或「音效」）',
        };
      }
      if (existingImgCnt >= 1) {
        return { ok: false, reason: '看图配乐最多支持 1 张情绪参考图' };
      }
      return { ok: true, resolvedSlot: 'reference' };
    }

    if (srcMod === 'audio') {
      if (existingImgCnt > 0) {
        return { ok: false, reason: '音频节点已接入看图配乐参考图，不能同时混用参考音频' };
      }
      if (purpose === 'music' || purpose === 'sfx') {
        return {
          ok: false,
          reason: '音乐/音效模式不支持参考音频克隆（音色克隆请先将用途切为「语音」）',
        };
      }
      if (existingAudCnt >= MAX_AUDIO_REFS_FOR_AUDIO_CLONE) {
        return {
          ok: false,
          reason: `音色克隆最多支持 ${MAX_AUDIO_REFS_FOR_AUDIO_CLONE} 段参考音频`,
        };
      }
      return { ok: true, resolvedSlot: 'reference' };
    }
  }

  return { ok: false, reason: '不支持连接此类型节点' };
}

/** Return allowed new-node modalities & initial patches when dropping a dragged wire onto empty canvas! */
export interface DropCreateCandidate {
  modality: NodeModality;
  label: string;
  desc: string;
  initialPatch?: {
    model?: string;
    params?: Record<string, unknown>;
  };
  edgeSlot?: EdgeSlotKind;
}

export function getCompatibleDropCreateCandidates(
  anchorNode: LumenMediaNode,
  direction: 'downstream' | 'upstream',
): DropCreateCandidate[] {
  const m = anchorNode.data.modality;
  if (direction === 'downstream') {
    if (m === 'text') {
      return [
        { modality: 'image', label: '衍生图片', desc: '按当前文案生成画面或分镜帧' },
        { modality: 'video', label: '衍生视频', desc: '按当前脚本生成动态镜头' },
        { modality: 'audio', label: '衍生音频', desc: '按当前台词/歌词合成配音或配乐' },
        { modality: 'text', label: '衍生文本', desc: '续写、拆解分镜或改写文案' },
      ];
    }
    if (m === 'image') {
      const imgUrl = anchorNode.data.output?.url || anchorNode.data.output?.thumbnail_url;
      return [
        {
          modality: 'video',
          label: '衍生首帧视频',
          desc: '以当前图片作为首帧生成动态镜头',
          initialPatch: {
            params: {
              video_mode: 'first_last',
              ...(imgUrl ? { first_frame_url: imgUrl } : {}),
            },
          },
          edgeSlot: 'first_frame',
        },
        {
          modality: 'image',
          label: '衍生参考图片',
          desc: '保持角色/画风一致生成新画面',
          edgeSlot: 'reference',
        },
        {
          modality: 'audio',
          label: '看图配乐',
          desc: '根据画面光影与氛围合成背景音乐',
          initialPatch: { params: { purpose: 'music' } },
          edgeSlot: 'reference',
        },
        {
          modality: 'text',
          label: '看图写词 / 审片',
          desc: '提炼分镜脚本、反推提示词或视觉分析',
          edgeSlot: 'reference',
        },
      ];
    }
    if (m === 'video') {
      return [
        {
          modality: 'video',
          label: '尾帧接戏下一镜',
          desc: '以本镜尾帧作为下一镜首帧无缝续拍',
          initialPatch: { params: { video_mode: 'first_last' } },
          edgeSlot: 'first_frame',
        },
        {
          modality: 'video',
          label: '全能参考衍生视频',
          desc: '参考当前视频运镜与画面生成新镜头',
          initialPatch: { params: { video_mode: 'reference' } },
          edgeSlot: 'video_ref',
        },
        {
          modality: 'text',
          label: '多模态视频解析',
          desc: '使用 Doubao Seed 2.1 提炼剧情与分镜文案',
          initialPatch: { model: 'volcengine:doubao-seed-2-1-pro-260915' },
          edgeSlot: 'video_ref',
        },
      ];
    }
    // m === 'audio'
    return [
      {
        modality: 'video',
        label: '音画同步驱动视频',
        desc: '对口型配音驱动或配乐卡点生成视频',
        initialPatch: { params: { video_mode: 'reference' } },
        edgeSlot: 'audio_drive',
      },
      {
        modality: 'audio',
        label: '音色克隆新配音',
        desc: '克隆当前人声音色合成新台词',
        initialPatch: { params: { purpose: 'voice' } },
        edgeSlot: 'reference',
      },
      {
        modality: 'text',
        label: '多模态音频解析',
        desc: '使用 Doubao Seed 2.1 听音转写与内容提炼',
        initialPatch: { model: 'volcengine:doubao-seed-2-1-pro-260915' },
        edgeSlot: 'reference',
      },
    ];
  }

  // direction === 'upstream' (dragged backwards from `target` handle onto empty canvas!)
  if (isUploadedStaticMediaNode(anchorNode) || anchorNode.data.locked) {
    return [];
  }
  if (m === 'text') {
    return [
      { modality: 'text', label: '接入文本参考', desc: '分镜脚本、设定文档或文案' },
      { modality: 'image', label: '接入图片参考', desc: '用于看图写词或视觉分析', edgeSlot: 'reference' },
      { modality: 'video', label: '接入视频参考', desc: '用于视频内容理解（自动切 Seed 2.1）', edgeSlot: 'video_ref' },
      { modality: 'audio', label: '接入音频参考', desc: '用于音频内容理解（自动切 Seed 2.1）', edgeSlot: 'reference' },
    ];
  }
  if (m === 'image') {
    return [
      { modality: 'image', label: '接入参考图', desc: '角色造型、构图与画风参考', edgeSlot: 'reference' },
      { modality: 'text', label: '接入文本参考', desc: '分镜脚本或正向提示词上下文' },
    ];
  }
  if (m === 'video') {
    const isSeedance20 = resolveCanonicalNodeModel('video', anchorNode.data.model).endsWith(
      'doubao-seedance-2-0',
    );
    const items: DropCreateCandidate[] = [
      { modality: 'image', label: '接入关键帧 / 参考图', desc: '首尾帧或视觉角色参考' },
      { modality: 'text', label: '接入镜头脚本', desc: '运镜调度与台词脚本参考' },
    ];
    if (!isSeedance20) {
      items.push(
        { modality: 'audio', label: '接入音频驱动', desc: '对口型配音或节拍配乐驱动', edgeSlot: 'audio_drive' },
        { modality: 'video', label: '接入参考视频', desc: '运镜参考或尾帧续接', edgeSlot: 'video_ref' },
      );
    }
    return items;
  }
  // m === 'audio'
  const purpose = resolveEffectiveAudioPurposeForValidation(anchorNode);
  const audItems: DropCreateCandidate[] = [
    { modality: 'text', label: '接入台词 / 歌词文本', desc: '旁白脚本、歌词或声音描述' },
  ];
  if (purpose === 'voice') {
    audItems.push({
      modality: 'audio',
      label: '接入音色参考音频',
      desc: '零样本克隆该音频人声',
      edgeSlot: 'reference',
    });
  } else {
    audItems.push({
      modality: 'image',
      label: '接入看图配乐参考图',
      desc: '根据画面情绪生成契合配乐',
      edgeSlot: 'reference',
    });
  }
  return audItems;
}
