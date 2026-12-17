import {
  getImageModelCapabilities,
  getShortNodeModelLabel,
  getVideoModelCapabilities,
  isHappyWanVideoModel,
  isSeedance20Model,
  isSeedance25FlagshipModel,
  isSeedance25FlashModel,
  isSeedAudio15Model,
  isVoiceCloneAudioModel,
  resolveCanonicalNodeModel,
} from '@/config/models';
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
export const MAX_IMAGE_REFS_FOR_VIDEO_OMNI = 30;
export const MAX_AUDIO_REFS_FOR_VIDEO_OMNI = 10;
export const MAX_VIDEO_REFS_FOR_VIDEO_OMNI = 10;
export const MAX_TOTAL_REFS_FOR_VIDEO_OMNI = 50;
export const MAX_IMAGE_REFS_FOR_SEEDANCE_FLASH = 10;
export const MAX_AUDIO_REFS_FOR_SEEDANCE_FLASH = 5;
export const MAX_VIDEO_REFS_FOR_SEEDANCE_FLASH = 5;
export const MAX_TOTAL_REFS_FOR_SEEDANCE_FLASH = 20;
export const MAX_IMAGE_REFS_FOR_SEEDANCE_20 = 9;
export const MAX_AUDIO_REFS_FOR_SEEDANCE_20 = 3;
export const MAX_VIDEO_REFS_FOR_SEEDANCE_20 = 3;
export const MAX_TOTAL_REFS_FOR_SEEDANCE_20 = 15;
export const MAX_IMAGE_REFS_FOR_HAPPYWAN = 50;
export const MAX_AUDIO_REFS_FOR_HAPPYWAN = 10;
export const MAX_VIDEO_REFS_FOR_HAPPYWAN = 10;
export const MAX_AUDIO_REFS_FOR_AUDIO_CLONE = 3;
export const MAX_AUDIO_REFS_FOR_VOICE_CLONE = 1;
export const MAX_AUDIO_REFS_FOR_SEED_AUDIO_1_5 = 6;
export const SEED_AUDIO_1_5_MODEL_ID = 'volcengine:doubao-seed-audio-1-5-261128';

export interface VideoRefCounts {
  images: number;
  videos: number;
  audios: number;
}

export interface VideoModelRefLimits {
  label: string;
  maxImages: number;
  maxVideos: number;
  maxAudios: number;
  maxTotal: number;
  allowsPureAudio: boolean;
}

export function getVideoModelRefLimits(rawModel?: unknown): VideoModelRefLimits {
  const canonical = resolveCanonicalNodeModel('video', rawModel);
  const caps = getVideoModelCapabilities(canonical);
  return {
    label: getShortNodeModelLabel('video', canonical),
    maxImages: caps.maxImages,
    maxVideos: caps.maxVideos,
    maxAudios: caps.maxAudios,
    maxTotal: caps.maxTotalRefs,
    allowsPureAudio: caps.allowsPureAudio,
  };
}

export function getVideoModelRefBlockReason(
  targetModel: unknown,
  refCounts: VideoRefCounts,
): string | null {
  const limits = getVideoModelRefLimits(targetModel);
  if (refCounts.images > limits.maxImages) {
    return `已接入 ${refCounts.images} 张参考图，超过 ${limits.label} 上限（最多 ${limits.maxImages} 张）`;
  }
  if (refCounts.videos > limits.maxVideos) {
    return `已接入 ${refCounts.videos} 段参考视频，超过 ${limits.label} 上限（最多 ${limits.maxVideos} 段）`;
  }
  if (refCounts.audios > limits.maxAudios) {
    return `已接入 ${refCounts.audios} 段参考音频，超过 ${limits.label} 上限（最多 ${limits.maxAudios} 段）`;
  }
  const total = refCounts.images + refCounts.videos + refCounts.audios;
  if (total > limits.maxTotal) {
    return `已接入 ${total} 个多模态参考，超过 ${limits.label} 总数上限（最多 ${limits.maxTotal} 个）`;
  }
  if (!limits.allowsPureAudio && refCounts.audios > 0 && refCounts.images === 0 && refCounts.videos === 0) {
    return `${limits.label} 不支持纯音频参考，需至少接入 1 张图片或 1 段视频`;
  }
  return null;
}

function coerceFlagBool(val: unknown): boolean {
  if (typeof val === 'boolean') return val;
  if (typeof val === 'number') return val !== 0;
  if (typeof val === 'string') {
    const s = val.trim().toLowerCase();
    return s === '1' || s === 'true' || s === 'yes' || s === 'on';
  }
  return false;
}

export function getVideoModelSwitchBlockReason(
  targetModel: unknown,
  refCounts: VideoRefCounts,
  params?: Record<string, unknown> | null,
): string | null {
  const refReason = getVideoModelRefBlockReason(targetModel, refCounts);
  if (refReason) return refReason;

  const canonical = resolveCanonicalNodeModel('video', targetModel);
  const caps = getVideoModelCapabilities(canonical);
  const label = getShortNodeModelLabel('video', canonical);
  const p = params ?? {};

  const resStr = String(p.resolution ?? '').trim().toLowerCase();
  if (isSeedance25FlashModel(canonical) && (resStr === '1080p' || resStr === '4k')) {
    return `${label} 仅支持 480p / 720p（当前为 ${resStr.toUpperCase()}）`;
  }
  if (isHappyWanVideoModel(canonical) && resStr === '4k') {
    return `${label} 最高支持 1080p，不支持 4K`;
  }

  const hasDraftTask = Boolean(
    typeof p.draft_task_id === 'string' && p.draft_task_id.trim(),
  );
  if (hasDraftTask && !isSeedance25FlagshipModel(canonical)) {
    return `样片升清任务仅支持 Seedance 2.5 旗舰版`;
  }
  const hasDraftFlag = 'is_draft' in p ? coerceFlagBool(p.is_draft) : coerceFlagBool(p.draft);
  if (hasDraftFlag && !caps.supportsDraft) {
    return `${label} 不支持样片 (draft) 模式`;
  }

  const rawDurStr = String(p.duration ?? '').trim().toLowerCase();
  if (
    rawDurStr !== '' &&
    rawDurStr !== '-1' &&
    rawDurStr !== 'auto' &&
    rawDurStr !== 'adaptive' &&
    p.duration !== -1
  ) {
    let durNum = Number.NaN;
    if (typeof p.duration === 'number') {
      durNum = p.duration;
    } else {
      const durMatch = rawDurStr.match(/^-?\d+(?:\.\d+)?/);
      if (durMatch) {
        durNum = Number.parseFloat(durMatch[0]);
      }
    }
    if (Number.isFinite(durNum) && durNum > 0 && durNum > caps.maxDuration) {
      return `${label} 最长支持 ${caps.maxDuration}s（当前 ${Math.round(durNum)}s）`;
    }
  }

  const outFmt = String(p.output_format ?? '').trim().toLowerCase();
  if (outFmt === 'mov' && !caps.supportsMov) {
    return `${label} 不支持 MOV 封装输出`;
  }

  return null;
}

const IMAGE_CUSTOM_SIZE_RE = /^\s*(\d+)\s*[xX×]\s*(\d+)\s*$/;
const SEEDREAM_5_0_MAX_PIXELS = 4_624_220;
const IMAGE_CUTOUT_HINT_RE = /抠图|透明抠图|去背景|去除背景|透明底|cutout|remove background/i;

function collectImageParamRefUrls(raw: unknown, out: Set<string>): void {
  if (typeof raw === 'string') {
    const s = raw.trim();
    if (s) out.add(s);
  } else if (Array.isArray(raw)) {
    for (const item of raw) {
      if (typeof item === 'string') {
        const s = item.trim();
        if (s) out.add(s);
      } else if (item && typeof item === 'object' && 'url' in item) {
        const s = String((item as Record<string, unknown>).url ?? '').trim();
        if (s) out.add(s);
      }
    }
  }
}

export function getImageModelSwitchBlockReason(
  targetModel: string,
  params?: Record<string, unknown> | null,
  refImageCount = 0,
  options?: { prompt?: string; sourceMimeType?: string },
): string | null {
  const canonical = resolveCanonicalNodeModel('image', targetModel);
  const caps = getImageModelCapabilities(canonical);
  const label = getShortNodeModelLabel('image', canonical);
  const p = params ?? {};

  const paramRefUrls = new Set<string>();
  collectImageParamRefUrls(p.reference_images, paramRefUrls);
  collectImageParamRefUrls(p.reference_image_url, paramRefUrls);
  collectImageParamRefUrls(p.image_url, paramRefUrls);
  const effRefImageCount = Math.max(refImageCount, paramRefUrls.size);

  if (!caps.resolutions.includes('4K')) {
    const rawSizePrimary =
      String(p.size ?? '').trim() || String(p.resolution ?? '').trim();
    const sizeCandidates = Array.from(
      new Set(
        [rawSizePrimary, String(p.size ?? '').trim(), String(p.resolution ?? '').trim()].filter(
          Boolean,
        ),
      ),
    );
    for (const rawSize of sizeCandidates) {
      if (rawSize.toUpperCase() === '4K' || rawSize.toUpperCase().includes('4K')) {
        return `${label} 最高支持 2K，4K 超清仅 Seedream 5.5 支持`;
      }
      const whMatch = IMAGE_CUSTOM_SIZE_RE.exec(rawSize);
      if (whMatch) {
        const wPx = Number.parseInt(whMatch[1], 10);
        const hPx = Number.parseInt(whMatch[2], 10);
        if (Number.isFinite(wPx) && Number.isFinite(hPx) && wPx * hPx > SEEDREAM_5_0_MAX_PIXELS) {
          return `${label} 总像素上限为 2K（≤4,624,220 像素），当前 ${wPx}x${hPx} 超限，请保持 Seedream 5.5`;
        }
      }
    }
  }

  const wantsTransparent =
    coerceFlagBool(p.transparent_bg) ||
    String(p.background ?? '').trim().toLowerCase() === 'transparent';
  if (wantsTransparent) {
    if (!caps.supportsT2RGBA && effRefImageCount !== 1) {
      return '文生透明底或多图透明抠图仅 Seedream 5.5 支持';
    }
    if (!caps.supportsRgbCutout && effRefImageCount === 1) {
      const srcMime = String(
        options?.sourceMimeType ?? p.source_mime_type ?? p.mime_type ?? '',
      )
        .trim()
        .toLowerCase();
      const studioMode = String(p.studio_mode ?? p.mode ?? '').trim().toLowerCase();
      const promptHint = String(options?.prompt ?? p.prompt ?? '').trim();
      const hasRgbCutoutHint =
        coerceFlagBool(p.cutout) ||
        studioMode === 'cutout' ||
        p.has_alpha === false ||
        p.source_has_alpha === false ||
        Boolean(srcMime && srcMime !== 'image/png') ||
        IMAGE_CUTOUT_HINT_RE.test(promptHint);
      const confirmedRgba = p.source_has_alpha === true;
      if (!confirmedRgba || hasRgbCutoutHint) {
        return `${label} 仅支持单张已带透明通道 PNG，不支持普通 RGB 抠图，请保持 Seedream 5.5`;
      }
    }
  }

  if (coerceFlagBool(p.layer_decomposition) && !caps.supportsLayerOptions) {
    const layerOpts = p.layer_decomposition_options;
    const layerOptsRec =
      layerOpts && typeof layerOpts === 'object' && !Array.isArray(layerOpts)
        ? (layerOpts as Record<string, unknown>)
        : null;
    const has55LayerOpts =
      (layerOptsRec !== null &&
        (layerOptsRec.max_images != null || layerOptsRec.text_recognition != null)) ||
      p.max_images != null ||
      p.text_recognition != null;
    if (has55LayerOpts) {
      return '精细图层数量控制与富文本 OCR 仅 Seedream 5.5 支持';
    }
  }

  if (!caps.supportsFastOptimize) {
    const optPrompt = p.optimize_prompt_options;
    const optPromptRec =
      optPrompt && typeof optPrompt === 'object' && !Array.isArray(optPrompt)
        ? (optPrompt as Record<string, unknown>)
        : null;
    const optMode = (
      String(optPromptRec?.mode ?? '').trim() || String(p.optimize_prompt_mode ?? '').trim()
    ).toLowerCase();
    if (optMode === 'fast') {
      return `${label} 不支持 optimize_prompt_options.mode='fast'（仅 Seedream 5.0 Pro 支持）`;
    }
  }

  return null;
}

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

export function isDerivedEdge(edge: LumenEdge | null | undefined): boolean {
  const data = edge?.data;
  if (!data || typeof data !== 'object') return false;
  if (typeof data.relation === 'string' && data.relation.trim().toLowerCase() === 'derived') {
    return true;
  }
  const nestedMeta = (data.edge_meta ?? data.edgeMeta) as Record<string, unknown> | undefined;
  if (nestedMeta && typeof nestedMeta === 'object') {
    const rel = nestedMeta.relation;
    if (typeof rel === 'string' && rel.trim().toLowerCase() === 'derived') {
      return true;
    }
  }
  return false;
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
): 'music' | 'voice' | 'sfx' | 'separate' | 'dubbing' {
  const params = target.data.params;
  const canonicalAudioModel = resolveCanonicalNodeModel('audio', target.data.model);
  if (isVoiceCloneAudioModel(canonicalAudioModel)) {
    return 'voice';
  }
  const is15 = isSeedAudio15Model(canonicalAudioModel);
  const rawP = String(params?.purpose ?? '').trim().toLowerCase();
  const rawTask = String(params?.audio_task_type ?? '').trim().toLowerCase();
  const isSeparateToken = (v: string) =>
    v === 'separate' || v === 'split' || v === 'stem' || v === 'stems';
  const isDubbingToken = (v: string) =>
    v === 'dubbing' || v === 'dub' || v === 'translate_dub';
  const isExplicitGenerateTask = (v: string) =>
    v === 'generate' || v === 'tts' || v === 'voice' || v === 'music' || v === 'sfx';

  if (is15) {
    if (isSeparateToken(rawTask)) {
      return 'separate';
    }
    if (isDubbingToken(rawTask)) {
      return 'dubbing';
    }
    if (!isExplicitGenerateTask(rawTask)) {
      if (isSeparateToken(rawP)) {
        return 'separate';
      }
      if (isDubbingToken(rawP)) {
        return 'dubbing';
      }
      if (
        !rawP &&
        !rawTask &&
        params?.dubbing_config &&
        typeof params.dubbing_config === 'object' &&
        !Array.isArray(params.dubbing_config) &&
        Object.keys(params.dubbing_config as Record<string, unknown>).length > 0
      ) {
        return 'dubbing';
      }
    }
  } else if (isSeparateToken(rawP) || isDubbingToken(rawP)) {
    return 'voice';
  }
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
  return hasVoiceOrSub || is15 ? 'voice' : 'music';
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
    if (isDerivedEdge(e)) continue;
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
    const refLimits = getVideoModelRefLimits(vidModel);
    const maxImgRefsForVideo = refLimits.maxImages;
    const maxAudRefsForVideo = refLimits.maxAudios;
    const maxVidRefsForVideo = refLimits.maxVideos;
    const maxTotalRefsForVideo = refLimits.maxTotal;
    const existingTotalMediaRefs = incoming.filter(
      (i) =>
        i.sourceNode.data.modality === 'image' ||
        i.sourceNode.data.modality === 'video' ||
        i.sourceNode.data.modality === 'audio',
    ).length;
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
            omni_reference_task_type: null,
            [requestedSlot === 'first_frame' ? 'first_frame_url' : 'last_frame_url']:
              srcImgUrl || null,
          }),
        };
      }

      if (requestedSlot === 'reference') {
        const imgCnt = incoming.filter((i) => i.sourceNode.data.modality === 'image').length;
        if (imgCnt >= maxImgRefsForVideo) {
          return {
            ok: false,
            reason: `${refLimits.label} 最多支持 ${maxImgRefsForVideo} 张参考图`,
          };
        }
        if (existingTotalMediaRefs >= maxTotalRefsForVideo) {
          return {
            ok: false,
            reason: `${refLimits.label} 多模态参考总数最多支持 ${maxTotalRefsForVideo} 个`,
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
      if (videoMode === 'first_last') {
        const srcUrl =
          sourceNode.data.output?.url || sourceNode.data.output?.thumbnail_url || '';
        if (!effFfTaken) {
          return {
            ok: true,
            resolvedSlot: 'first_frame',
            targetParamsPatch: withOldSlotCleanup('first_frame', {
              video_mode: 'first_last',
              omni_reference_task_type: null,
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
              omni_reference_task_type: null,
              last_frame_url: srcUrl || null,
            }),
          };
        }
        return {
          ok: false,
          reason: '首尾帧已满 2 张（首帧+尾帧）；如需多图参考请先切为「全能参考」模式',
        };
      }

      const imgCnt = incoming.filter((i) => i.sourceNode.data.modality === 'image').length;
      if (imgCnt >= maxImgRefsForVideo) {
        return {
          ok: false,
          reason: `${refLimits.label} 最多支持 ${maxImgRefsForVideo} 张参考图`,
        };
      }
      if (existingTotalMediaRefs >= maxTotalRefsForVideo) {
        return {
          ok: false,
          reason: `${refLimits.label} 多模态参考总数最多支持 ${maxTotalRefsForVideo} 个`,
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
      const hasVisualRef =
        incoming.some(
          (i) => i.sourceNode.data.modality === 'image' || i.sourceNode.data.modality === 'video',
        ) ||
        paramFfValid ||
        paramLfValid;
      if (!refLimits.allowsPureAudio && !hasVisualRef) {
        return {
          ok: false,
          reason: `${refLimits.label} 不支持纯音频参考，请先接入至少 1 张图片或 1 段视频后再连入音频`,
        };
      }
      const audCnt = incoming.filter((i) => i.sourceNode.data.modality === 'audio').length;
      if (audCnt >= maxAudRefsForVideo) {
        return {
          ok: false,
          reason: `${refLimits.label} 最多支持接入 ${maxAudRefsForVideo} 段参考音频`,
        };
      }
      if (existingTotalMediaRefs >= maxTotalRefsForVideo) {
        return {
          ok: false,
          reason: `${refLimits.label} 多模态参考总数最多支持 ${maxTotalRefsForVideo} 个`,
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
            videoMode !== 'first_last'
              ? { video_mode: 'first_last', omni_reference_task_type: null }
              : { omni_reference_task_type: null },
          ),
        };
      }
      const vidRefCnt = incoming.filter(
        (i) =>
          i.sourceNode.data.modality === 'video' &&
          i.edge.data?.slot !== 'first_frame' &&
          i.edge.data?.slot !== 'last_frame',
      ).length;
      if (vidRefCnt >= maxVidRefsForVideo) {
        return {
          ok: false,
          reason: `${refLimits.label} 最多支持接入 ${maxVidRefsForVideo} 段参考视频`,
        };
      }
      if (existingTotalMediaRefs >= maxTotalRefsForVideo) {
        return {
          ok: false,
          reason: `${refLimits.label} 多模态参考总数最多支持 ${maxTotalRefsForVideo} 个`,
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
    const audModel = resolveCanonicalNodeModel('audio', targetNode.data.model);
    const isVoiceClone = isVoiceCloneAudioModel(audModel);
    const isAudio15 = isSeedAudio15Model(audModel);
    const audioModelLabel = getShortNodeModelLabel('audio', audModel);
    const purpose = resolveEffectiveAudioPurposeForValidation(targetNode);
    const tParamsA = targetNode.data.params ?? {};
    const rawTaskA = String(tParamsA.audio_task_type ?? '').trim().toLowerCase();
    const effTaskA: 'separate' | 'dubbing' | 'generate' = !isAudio15
      ? 'generate'
      : rawTaskA === 'separate' || rawTaskA === 'dubbing' || rawTaskA === 'generate'
        ? rawTaskA
        : purpose === 'separate'
          ? 'separate'
          : purpose === 'dubbing'
            ? 'dubbing'
            : 'generate';

    if (
      requestedSlot === 'first_frame' ||
      requestedSlot === 'last_frame' ||
      requestedSlot === 'audio_drive'
    ) {
      return { ok: false, reason: `音频节点不支持 ${requestedSlot} 槽位` };
    }
    if (requestedSlot === 'video_ref' && srcMod !== 'video') {
      return { ok: false, reason: 'video_ref 槽位仅支持接入视频节点' };
    }

    const existingImgCnt = incoming.filter((i) => i.sourceNode.data.modality === 'image').length;
    const existingAudCnt = incoming.filter((i) => i.sourceNode.data.modality === 'audio').length;
    const existingVidCnt = incoming.filter((i) => i.sourceNode.data.modality === 'video').length;

    if (isVoiceClone) {
      if (srcMod === 'video') {
        return {
          ok: false,
          reason: '专业声音复刻仅接收纯音频节点，请先在视频节点点击「提取音轨」',
        };
      }
      if (srcMod === 'image') {
        return {
          ok: false,
          reason: `${audioModelLabel} 仅支持文本台词与纯音频参考，不支持接入参考图片`,
        };
      }
      if (srcMod === 'text') {
        return { ok: true };
      }
      if (srcMod === 'audio') {
        if (existingAudCnt >= MAX_AUDIO_REFS_FOR_VOICE_CLONE) {
          return {
            ok: false,
            reason: `${audioModelLabel} 最多接入 ${MAX_AUDIO_REFS_FOR_VOICE_CLONE} 段参考音频（推荐 3~20 秒清晰人声）`,
          };
        }
        const rawP = String(tParamsA.purpose ?? '').trim().toLowerCase();
        const needsVoicePurpose = rawP !== 'voice' || rawTaskA !== 'generate';
        return {
          ok: true,
          resolvedSlot: 'reference',
          ...(needsVoicePurpose
            ? { targetParamsPatch: { purpose: 'voice', audio_task_type: 'generate' } }
            : {}),
        };
      }
    }

    if (srcMod === 'video') {
      if (effTaskA === 'separate') {
        return { ok: false, reason: '音频分轨模式仅支持接入 1 段音频，不支持接入视频' };
      }
      if (existingImgCnt > 0) {
        return { ok: false, reason: '音频节点已接入参考图片，不能同时混用参考视频' };
      }
      if (effTaskA === 'dubbing' && existingAudCnt > 0) {
        return { ok: false, reason: '视频翻配模式仅支持接入 1 段源视频，不能混用参考音频' };
      }
      if (existingVidCnt >= 1) {
        return { ok: false, reason: 'Seed Audio 1.5 最多支持接入 1 段参考/翻配视频' };
      }
      const srcOutRec = (sourceNode.data.output ?? {}) as Record<string, unknown>;
      const srcParamsRec = sourceNode.data.params ?? {};
      const srcRes = String(srcOutRec.resolution || srcParamsRec.resolution || '')
        .trim()
        .toLowerCase();
      const srcW = Number(srcOutRec.width ?? 0);
      const srcH = Number(srcOutRec.height ?? 0);
      if (
        srcRes === '4k' ||
        srcRes === '2160p' ||
        (Number.isFinite(srcW) && Number.isFinite(srcH) && srcW > 0 && srcH > 0 && srcW * srcH > 2086876)
      ) {
        return {
          ok: false,
          reason: 'Seed Audio 1.5 参考/翻配视频最高支持 1080p（像素不超过 2,086,876），不支持接入 4K 视频',
        };
      }
      const rawSrcDur = srcOutRec.duration ?? srcParamsRec.duration;
      const parsedSrcDur =
        typeof rawSrcDur === 'number'
          ? rawSrcDur
          : typeof rawSrcDur === 'string' && rawSrcDur.trim() !== ''
            ? Number(rawSrcDur)
            : Number.NaN;
      let effSrcDur = parsedSrcDur;
      if (Number.isFinite(effSrcDur) && effSrcDur > 3600) {
        effSrcDur = effSrcDur / 1000;
      }
      if (
        Number.isFinite(effSrcDur) &&
        effSrcDur > 0 &&
        (effSrcDur < 3.95 || effSrcDur > 360.05)
      ) {
        return {
          ok: false,
          reason: `Seed Audio 1.5 参考/翻配视频时长需在 4 ~ 360 秒之间（当前约 ${Math.round(effSrcDur)}s）`,
        };
      }
      if (!isAudio15) {
        return {
          ok: true,
          resolvedSlot: 'video_ref',
          targetModelPatch: SEED_AUDIO_1_5_MODEL_ID,
          targetParamsPatch: {
            purpose: 'voice',
            audio_task_type: 'generate',
          },
          adaptationNotice: '已自动升级为 Seed Audio 1.5（语音模式）以支持视频参考配音 / 视频翻配',
        };
      }
      return { ok: true, resolvedSlot: 'video_ref' };
    }

    if (srcMod === 'text') {
      return { ok: true };
    }

    if (srcMod === 'image') {
      if (effTaskA === 'separate' || effTaskA === 'dubbing') {
        return { ok: false, reason: '音频分轨/视频翻配模式不支持接入参考图片' };
      }
      if (existingAudCnt > 0 || existingVidCnt > 0) {
        return { ok: false, reason: '音频节点已接入参考音频或视频，不能同时混用参考图片' };
      }
      if (!isAudio15 && purpose === 'voice') {
        return {
          ok: false,
          reason: 'Seed Audio 1.0 语音配音模式不支持接入图片（看图配乐请切为「音乐」或改用 Seed Audio 1.5）',
        };
      }
      if (existingImgCnt >= 1) {
        return { ok: false, reason: '音频节点最多支持 1 张参考图' };
      }
      return { ok: true, resolvedSlot: 'reference' };
    }

    if (srcMod === 'audio') {
      if (effTaskA === 'dubbing') {
        return { ok: false, reason: '视频翻配模式仅支持接入 1 段源视频，不支持接入参考音频' };
      }
      if (existingImgCnt > 0) {
        return { ok: false, reason: '音频节点已接入参考图片，不能同时混用参考音频' };
      }
      const hasExplicitPurpose = Boolean(String(tParamsA.purpose ?? '').trim());
      let effPurposeForAud = purpose;
      const autoVoicePatch: Record<string, unknown> = {};
      if (!hasExplicitPurpose && effTaskA !== 'separate') {
        effPurposeForAud = 'voice';
        autoVoicePatch.purpose = 'voice';
      }
      if (!isAudio15 && (effPurposeForAud === 'music' || effPurposeForAud === 'sfx')) {
        return {
          ok: false,
          reason: 'Seed Audio 1.0 音乐/音效模式不支持参考音频克隆（音色克隆请将用途切为「语音」）',
        };
      }
      if (isAudio15 && effTaskA === 'separate') {
        if (existingAudCnt >= 1) {
          return { ok: false, reason: 'Seed Audio 1.5 音频分轨最多支持 1 段待分轨音频' };
        }
        return { ok: true, resolvedSlot: 'reference' };
      }
      const rawTargetVoice =
        [tParamsA.voice_id, tParamsA.voice_type, tParamsA.speaker, tParamsA.voice]
          .map((v) => String(v ?? '').trim())
          .find(Boolean) ?? '';
      const hasActiveTargetVoice =
        effTaskA === 'generate' &&
        effPurposeForAud !== 'music' &&
        effPurposeForAud !== 'sfx' &&
        effPurposeForAud !== 'separate' &&
        Boolean(rawTargetVoice) &&
        rawTargetVoice.toLowerCase() !== 'auto';
      const maxAud = isAudio15 ? MAX_AUDIO_REFS_FOR_SEED_AUDIO_1_5 : MAX_AUDIO_REFS_FOR_AUDIO_CLONE;
      const effectiveAudCount = existingAudCnt + (hasActiveTargetVoice ? 1 : 0);
      if (effectiveAudCount >= maxAud) {
        const audioModelLabel = isAudio15 ? 'Seed Audio 1.5' : 'Seed Audio 1.0';
        return {
          ok: false,
          reason: hasActiveTargetVoice
            ? `${audioModelLabel} 参考音频与节点音色合计最多 ${maxAud} 段`
            : `参考音频/音色克隆最多支持 ${maxAud} 段音频`,
        };
      }
      return {
        ok: true,
        resolvedSlot: 'reference',
        ...(Object.keys(autoVoicePatch).length > 0 ? { targetParamsPatch: autoVoicePatch } : {}),
      };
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
          modality: 'audio',
          label: '参考视频配音 (1.5)',
          desc: '使用 Seed Audio 1.5 看视频生成对白/旁白/音效',
          initialPatch: {
            model: SEED_AUDIO_1_5_MODEL_ID,
            params: { purpose: 'voice', audio_task_type: 'generate', include_video: false },
          },
          edgeSlot: 'video_ref',
        },
        {
          modality: 'audio',
          label: '视频翻配 (1.5)',
          desc: '使用 Seed Audio 1.5 克隆原声翻译翻配视频',
          initialPatch: {
            model: SEED_AUDIO_1_5_MODEL_ID,
            params: {
              purpose: 'dubbing',
              audio_task_type: 'dubbing',
              target_language: 'en',
              dialogue_enhancement: 'off',
              include_video: true,
              dubbing_config: { target_language: 'en', dialogue_enhancement: 'off' },
            },
          },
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
        modality: 'audio',
        label: '音频分轨 (1.5)',
        desc: '使用 Seed Audio 1.5 拆分为人声/BGM/音效多轨',
        initialPatch: {
          model: SEED_AUDIO_1_5_MODEL_ID,
          params: { purpose: 'separate', audio_task_type: 'separate' },
        },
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
    const isSeedance20 = isSeedance20Model(resolveCanonicalNodeModel('video', anchorNode.data.model));
    return [
      { modality: 'image', label: '接入关键帧 / 参考图', desc: isSeedance20 ? '首尾帧或全模态参考图（最多 9 张）' : '首尾帧或视觉角色参考' },
      { modality: 'text', label: '接入镜头脚本', desc: '运镜调度与台词脚本参考' },
      {
        modality: 'video',
        label: '接入参考视频',
        desc: isSeedance20 ? '运镜参考、视频编辑或延长（最多 3 段）' : '运镜参考、视频编辑或续拍',
        edgeSlot: 'video_ref',
      },
      {
        modality: 'audio',
        label: '接入音频驱动',
        desc: isSeedance20 ? '音画同步驱动（需配合图/视参考，最多 3 段）' : '对口型配音或节拍配乐驱动',
        edgeSlot: 'audio_drive',
      },
    ];
  }
  // m === 'audio'
  const audModel = resolveCanonicalNodeModel('audio', anchorNode.data.model);
  if (isVoiceCloneAudioModel(audModel)) {
    return [
      { modality: 'text', label: '接入台词 / 脚本文本', desc: '输入要复刻朗读的新台词文本' },
      {
        modality: 'audio',
        label: '接入参考人声音频',
        desc: '接入 1 段 3~20 秒清晰人声用于专业声音复刻',
        edgeSlot: 'reference',
      },
    ];
  }
  const isAudio15 = isSeedAudio15Model(audModel);
  const purpose = resolveEffectiveAudioPurposeForValidation(anchorNode);
  const rawTaskA = String(anchorNode.data.params?.audio_task_type ?? '').trim().toLowerCase();
  const effTaskA: 'separate' | 'dubbing' | 'generate' = !isAudio15
    ? 'generate'
    : rawTaskA === 'separate' || rawTaskA === 'dubbing' || rawTaskA === 'generate'
      ? rawTaskA
      : purpose === 'separate'
        ? 'separate'
        : purpose === 'dubbing'
          ? 'dubbing'
          : 'generate';

  if (isAudio15 && effTaskA === 'dubbing') {
    return [
      {
        modality: 'video',
        label: '接入待翻配视频',
        desc: '接入 1 段源视频进行多语种克隆翻配',
        edgeSlot: 'video_ref',
      },
    ];
  }
  if (isAudio15 && effTaskA === 'separate') {
    return [
      {
        modality: 'audio',
        label: '接入待分轨音频',
        desc: '接入 1 段待拆分人声/BGM/音效的音频',
        edgeSlot: 'reference',
      },
    ];
  }
  if (isAudio15) {
    return [
      { modality: 'text', label: '接入台词 / 脚本文本', desc: '旁白脚本、对白或声音描述' },
      {
        modality: 'audio',
        label: '接入音色参考音频',
        desc: '零样本克隆该音频人声（最多 6 段）',
        edgeSlot: 'reference',
      },
      {
        modality: 'video',
        label: '接入参考视频',
        desc: '看视频配音（TV2A/TAV2A）',
        edgeSlot: 'video_ref',
      },
      {
        modality: 'image',
        label: '接入参考人物图片',
        desc: '按画面人物气质匹配音色（与音视频互斥）',
        edgeSlot: 'reference',
      },
    ];
  }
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
