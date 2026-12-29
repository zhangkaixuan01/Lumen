import { useCopy } from '@/lib/localeText';
import { labelFor } from '@/lib/collaborationLabels';
import type { ApproveRunBatchOptions } from '@/api/agentRuns';
import { ApprovalContent, approvalPrompt, spokenScriptTooLong, videoEstimateHint } from './ApprovalContent';
import { approvalReferences } from './approvalReferences';
import { useApprovalSelection } from './useApprovalSelection';
import { memo, type ReactNode, useEffect, useMemo, useState } from 'react';
import {
  AlertCircle,
  AlertTriangle,
  ArrowUpRight,
  Bookmark,
  Check,
  ChevronDown,
  ChevronRight,
  Clock,
  Crosshair,
  HelpCircle,
  LayoutTemplate,
  Loader2,
  Lock,
  Mic,
  Plug,
  Settings,
  Sparkles,
  Trash2,
  UserRound,
  X,
  Zap,
} from 'lucide-react';
import { ApprovalBudget } from './ApprovalBudget';
import { fetchProviderSettingsApi, mapProviderSettingsToRuntimeStatus } from '@/api/settings';
import {
  formatCostCny,
  getModalityIcon,
} from '@/components/chat/chatHelpers';
import {
  ALL_AUDIO_VOICE_OPTIONS,
  AUDIO_MODELS,
  type AudioModelCapabilities,
  clampImageResolutionForModel,
  clampVideoDurationForModel,
  clampVideoRatioForModel,
  clampVideoResolutionForModel,
  estimateGenerationCostCny,
  getAudioModelCapabilities,
  getImageModelCapabilities,
  getMissingProviderHintForNodeModel,
  getShortNodeModelLabel,
  getVoicePresetProvider,
  HIGH_COST_APPROVAL_THRESHOLD_CNY,
  IMAGE_MODELS,
  isCosyVoiceAudioModel,
  isFlashNodeModel,
  isHappyWanVideoModel,
  isKling45VideoModel,
  isKlingVideoModel,
  isMiniMaxHailuo23FastModel,
  isMiniMaxMusicModel,
  isMiniMaxSpeechModel,
  isNodeModelProviderConfigured,
  isQwen3TtsVcModel,
  isSeedAudio15Model,
  isVoiceCloneAudioModel,
  isVolcengineIcl20Model,
  isVerbatimTtsAudioTarget,
  isSpokenAudioRequest,
  isWan22S2vModel,
  isWan27ImageProModel,
  isWan30VideoModel,
  shouldResetPresetVoice,
  resolveAudioPromptForModelSwitch,
  resolveCanonicalNodeModel,
  resolveTierTargetModel,
  TEXT_MODELS,
  VIDEO_MODELS,
} from '@/config/models';
import {
  getAudioModelSwitchBlockReason,
  getImageModelSwitchBlockReason,
  getTextModelSwitchBlockReason,
  getVideoModelSwitchBlockReason,
  type VideoModelSwitchOptions,
  type VideoRefCounts,
} from '@/lib/connectionValidator';
import { extractMediaUrlStrings, inferImageMimeFromUrl } from '@/lib/mediaParams';
import { hasMatchedCharacterCardImage } from '@/lib/templateSerializer';
import {
  mergeActiveCharacterCards,
  runWithoutTemporalHistory,
  useCanvasStore,
} from '@/store/useCanvasStore';
import { useChatStreamStore } from '@/store/useChatStreamStore';
import { type ProviderRuntimeStatus, useRuntimeStore } from '@/store/useRuntimeStore';
import type {
  AgentConfirmDisplayItem,
  AgentConfirmItem,
  AgentConfirmKind,
  CharacterCardItem,
  NodeModality,
  TaskBoardItem,
} from '@/types/canvas';

export type SelectiveApproveOptions = ApproveRunBatchOptions;

function focusAndSelectApprovalNode(nid: string): void {
  const rt = useRuntimeStore.getState();
  rt.pulseHighlightNode(nid);
  runWithoutTemporalHistory(() => {
    useCanvasStore.setState((s) => ({
      nodes: s.nodes.map((n) => ({ ...n, selected: n.id === nid })),
      graphMetaVersion: s.graphMetaVersion + 1,
    }));
  });
  rt.requestViewportFocus({ nodeIds: [nid], highlight: true, ts: Date.now() });
}

function canonicalizeParamValue(v: unknown): unknown {
  if (Array.isArray(v)) return v.map(canonicalizeParamValue);
  if (v && typeof v === 'object') {
    const rec = v as Record<string, unknown>;
    const out: Record<string, unknown> = {};
    for (const k of Object.keys(rec).sort()) {
      if (rec[k] !== undefined) out[k] = canonicalizeParamValue(rec[k]);
    }
    return out;
  }
  return v;
}

function haveParamsDiverged(
  mergedParams: Record<string, unknown>,
  taskParams?: Record<string, unknown> | null,
): boolean {
  return (
    JSON.stringify(canonicalizeParamValue(mergedParams)) !==
    JSON.stringify(canonicalizeParamValue(taskParams ?? {}))
  );
}

function collectParamMediaUrls(raw: unknown, out: Set<string>): void {
  for (const u of extractMediaUrlStrings(raw)) {
    out.add(u);
  }
}

function countParamMediaUrls(raw: unknown): number {
  const urls = new Set<string>();
  collectParamMediaUrls(raw, urls);
  return urls.size;
}

interface AudioTaskContextInput {
  modelSpec?: string;
  mergedParams: Record<string, unknown>;
  hasVideoInputEdge: boolean;
  hasImageInputEdge: boolean;
  audioInputEdgeCount: number;
  effectivePrompt?: string;
  hasKnownEmptyPrompt?: boolean;
}

interface AudioModelOptionStatus {
  id: string;
  label: string;
  shortLabel: string;
  compatible: boolean;
  configured: boolean;
  selectable: boolean;
  incompatReason?: string;
  unconfiguredReason?: string;
  caps: AudioModelCapabilities;
}

interface ResolvedAudioCompatibility {
  options: AudioModelOptionStatus[];
  compatibleOptions: AudioModelOptionStatus[];
  selectableOptions: AudioModelOptionStatus[];
  effPurpose: 'music' | 'voice' | 'sfx' | 'separate' | 'dubbing';
  hasVideoRef: boolean;
  hasImageRef: boolean;
  audioRefCount: number;
  hasAudioRef: boolean;
  hasVoiceCloneId: boolean;
  iclSpeakerSlot: string;
}

function resolveCompatibleAudioModels(
  item: AudioTaskContextInput,
  providerStatus: ProviderRuntimeStatus,
): ResolvedAudioCompatibility {
  const { mergedParams, hasVideoInputEdge, hasImageInputEdge, audioInputEdgeCount, modelSpec } =
    item;
  const hasVideoRef =
    hasVideoInputEdge ||
    countParamMediaUrls(mergedParams.reference_videos) > 0 ||
    countParamMediaUrls(mergedParams.reference_video_url) > 0;
  const hasImageRef =
    hasImageInputEdge ||
    countParamMediaUrls(mergedParams.reference_images) > 0 ||
    countParamMediaUrls(mergedParams.reference_image_url) > 0 ||
    countParamMediaUrls(mergedParams.image_url) > 0;
  const paramAudioRefs = Math.max(
    countParamMediaUrls(mergedParams.reference_audios),
    countParamMediaUrls(mergedParams.reference_audio_urls),
    countParamMediaUrls(mergedParams.reference_audio_url),
  );
  const hasVoiceRefAudioUrl = countParamMediaUrls(mergedParams.voice_reference_audio_url) > 0;
  const audioRefCount = Math.max(
    audioInputEdgeCount,
    paramAudioRefs,
    hasVoiceRefAudioUrl ? 1 : 0,
  );
  const hasAudioRef = audioRefCount > 0 || hasVoiceRefAudioUrl;

  const rawTask = String(mergedParams.audio_task_type ?? '').trim().toLowerCase();
  const rawPurpose = String(mergedParams.purpose ?? '').trim().toLowerCase();
  const hasDubbingCfg =
    rawTask !== 'generate' &&
    Boolean(
      mergedParams.dubbing_config &&
        typeof mergedParams.dubbing_config === 'object' &&
        Object.keys(mergedParams.dubbing_config as Record<string, unknown>).length > 0,
    );
  const voiceCloneId = String(mergedParams.voice_clone_id ?? '').trim();
  const rawVoiceRaw =
    [
      mergedParams.voice_id,
      mergedParams.voice_type,
      mergedParams.speaker_id,
      mergedParams.speaker,
      mergedParams.voice,
    ]
      .map((v) => String(v ?? '').trim())
      .find(Boolean) ?? '';
  const rawVoiceLower = rawVoiceRaw.toLowerCase();
  const hasCustomSpeakerUri =
    rawVoiceLower.startsWith('speaker://') || rawVoiceLower.startsWith('file://');
  const hasVoiceCloneId = Boolean(voiceCloneId || rawVoiceRaw.startsWith('vcl_'));

  let effPurpose: 'music' | 'voice' | 'sfx' | 'separate' | 'dubbing' = 'voice';
  const hasMusicParams =
    Boolean(String(mergedParams.lyrics ?? '').trim()) || mergedParams.is_instrumental === true;
  const taskOrPurpose = rawTask === 'generate' ? rawPurpose : rawTask || rawPurpose;
  if (isMiniMaxSpeechModel(modelSpec)) {
    effPurpose = 'voice';
  } else if (['separate', 'split', 'stem', 'stems'].includes(taskOrPurpose)) {
    effPurpose = 'separate';
  } else if (['dubbing', 'dub', 'translate_dub'].includes(taskOrPurpose) || hasDubbingCfg) {
    effPurpose = 'dubbing';
  } else if (['music', 'song', 'bgm'].includes(taskOrPurpose) || rawPurpose === 'music' || isMiniMaxMusicModel(modelSpec) || hasMusicParams) {
    effPurpose = 'music';
  } else if (['sfx', 'sound_effect'].includes(taskOrPurpose) || rawPurpose === 'sfx') {
    effPurpose = 'sfx';
  } else if (
    isVerbatimTtsAudioTarget(modelSpec ?? '', rawPurpose) ||
    rawPurpose === 'voice' ||
    rawPurpose === 'tts' ||
    rawPurpose === 'speech' ||
    rawPurpose === 'narration' ||
    rawPurpose === 'dialogue' ||
    hasVoiceCloneId ||
    Boolean(rawVoiceRaw) ||
    isMiniMaxSpeechModel(modelSpec) ||
    isVoiceCloneAudioModel(modelSpec) ||
    isSeedAudio15Model(modelSpec)
  ) {
    effPurpose = 'voice';
  } else {
    effPurpose = hasAudioRef && !hasVideoRef && !hasImageRef ? 'voice' : 'music';
  }

  const iclSpeakerSlot =
    (rawVoiceRaw.startsWith('S_') ? rawVoiceRaw : '') ||
    (typeof mergedParams.speaker_id === 'string' && mergedParams.speaker_id.trim().startsWith('S_')
      ? mergedParams.speaker_id.trim()
      : '') ||
    (providerStatus.volcengineIclSpeakerId?.trim() ?? '');

  const options: AudioModelOptionStatus[] = AUDIO_MODELS.map((m) => {
    const caps = getAudioModelCapabilities(m.id);
    let incompatReason: string | undefined;

    if (effPurpose === 'separate' && !caps.supportsSeparate) {
      incompatReason = '人声/伴奏分轨仅支持 Seed Audio 1.5';
    } else if (effPurpose === 'dubbing' && !caps.supportsDubbing) {
      incompatReason = '视频翻配仅支持 Seed Audio 1.5';
    } else if (effPurpose === 'voice' && isMiniMaxMusicModel(m.id)) {
      incompatReason = 'MiniMax Music 3.0 仅支持歌曲与配乐生成，不支持朗读配音';
    } else if (effPurpose === 'music' && !caps.supportsMusic) {
      incompatReason = '该模型仅支持人声配音，不支持配乐';
    } else if (effPurpose === 'sfx' && !caps.supportsSfx) {
      incompatReason = '该模型不支持音效生成';
    } else if (hasVideoRef && !caps.supportsVideoRef) {
      incompatReason = '已连参考视频，请先提取音轨或使用 Seed Audio 1.5';
    } else if (hasImageRef && !caps.supportsImageRef) {
      incompatReason = '该模型不支持图片参考';
    } else if (hasImageRef && effPurpose === 'voice' && !isSeedAudio15Model(m.id)) {
      incompatReason = '人物图配音 (TI2A) 需使用 Seed Audio 1.5';
    } else if (audioRefCount > caps.maxAudioRefs) {
      incompatReason = `已连 ${audioRefCount} 段参考音，超出该模型上限 (${caps.maxAudioRefs})`;
    } else if (hasCustomSpeakerUri && !isSeedAudio15Model(m.id)) {
      incompatReason = '自定义 speaker:// / file:// 音色需使用 Seed Audio 1.5';
    } else {
      const switchBlock = getAudioModelSwitchBlockReason(m.id, audioRefCount, mergedParams, {
        prompt: item.effectivePrompt,
        currentModel: modelSpec,
        hasKnownEmptyPrompt: item.hasKnownEmptyPrompt,
      });
      if (switchBlock) {
        incompatReason = switchBlock;
      }
    }

    let configured = true;
    let unconfiguredReason: string | undefined;
    if (providerStatus.loaded) {
      configured = isNodeModelProviderConfigured('audio', m.id, providerStatus);
      if (!configured) {
        unconfiguredReason =
          getMissingProviderHintForNodeModel('audio', m.id) || labelFor("未配置对应厂商 API Key");
      }
    }

    const compatible = !incompatReason;
    return {
      id: m.id,
      label: m.label,
      shortLabel: getShortNodeModelLabel('audio', m.id),
      compatible,
      configured,
      selectable: compatible && configured,
      incompatReason,
      unconfiguredReason,
      caps,
    };
  });

  const compatibleOptions = options.filter((o) => o.compatible);
  const selectableOptions = compatibleOptions.filter((o) => o.configured);
  return {
    options,
    compatibleOptions,
    selectableOptions,
    effPurpose,
    hasVideoRef,
    hasImageRef,
    audioRefCount,
    hasAudioRef,
    hasVoiceCloneId,
    iclSpeakerSlot,
  };
}

let approvalProviderHydratePromise: Promise<void> | null = null;

function useHydrateApprovalProviderStatus(hasPendingTasks: boolean): ProviderRuntimeStatus {
  const providerStatus = useRuntimeStore((s) => s.providerStatus);
  useEffect(() => {
    if (!hasPendingTasks) return;
    if (
      providerStatus.loaded &&
      providerStatus.dashscopeAudioEnabled !== undefined &&
      providerStatus.dashscopeKeyEnabled !== undefined &&
      providerStatus.volcengineIclEnabled !== undefined &&
      providerStatus.minimaxEnabled !== undefined &&
      providerStatus.klingEnabled !== undefined
    ) {
      return;
    }
    if (!approvalProviderHydratePromise) {
      approvalProviderHydratePromise = fetchProviderSettingsApi()
        .then((res) => {
          useRuntimeStore.getState().setProviderStatus(mapProviderSettingsToRuntimeStatus(res));
        })
        .catch(() => {})
        .finally(() => {
          approvalProviderHydratePromise = null;
        });
    }
  }, [
    hasPendingTasks,
    providerStatus.dashscopeAudioEnabled,
    providerStatus.dashscopeKeyEnabled,
    providerStatus.klingEnabled,
    providerStatus.loaded,
    providerStatus.minimaxEnabled,
    providerStatus.volcengineIclEnabled,
  ]);
  return providerStatus;
}

function resolveVideoTaskRefCounts(
  targetNodeId: string | undefined,
  mergedParams: Record<string, unknown>,
  edgeRefCountsByTargetId: Map<string, VideoRefCounts>,
  options?: {
    prompt?: string;
    activeCharacterCards?: readonly CharacterCardItem[];
  },
): VideoRefCounts {
  const edgeCounts = targetNodeId ? edgeRefCountsByTargetId.get(targetNodeId) : undefined;
  const paramImgUrls = new Set<string>();
  collectParamMediaUrls(mergedParams.reference_images, paramImgUrls);
  collectParamMediaUrls(mergedParams.first_frame_url, paramImgUrls);
  collectParamMediaUrls(mergedParams.last_frame_url, paramImgUrls);
  const paramVidUrls = new Set<string>();
  collectParamMediaUrls(mergedParams.reference_videos, paramVidUrls);
  collectParamMediaUrls(mergedParams.reference_video_url, paramVidUrls);
  const paramAudUrls = new Set<string>();
  collectParamMediaUrls(mergedParams.reference_audios, paramAudUrls);
  collectParamMediaUrls(mergedParams.reference_audio_urls, paramAudUrls);
  collectParamMediaUrls(mergedParams.audio_url, paramAudUrls);
  collectParamMediaUrls(mergedParams.driving_audio_url, paramAudUrls);
  let images = Math.max(edgeCounts?.images ?? 0, paramImgUrls.size);
  const rawVideoMode = String(
    mergedParams.omni_reference_task_type ?? mergedParams.video_mode ?? '',
  )
    .trim()
    .toLowerCase();
  if (images === 0 && rawVideoMode !== 'edit' && rawVideoMode !== 'extend') {
    const activeCards =
      options?.activeCharacterCards ??
      mergeActiveCharacterCards(
        useCanvasStore.getState().folderCharacterCards,
        useCanvasStore.getState().canvasCharacterCards,
      );
    const effPrompt = options?.prompt ?? String(mergedParams.prompt ?? '');
    if (
      hasMatchedCharacterCardImage({
        prompt: effPrompt,
        params: mergedParams,
        activeCards,
      })
    ) {
      images = 1;
    }
  }
  return {
    images,
    videos: Math.max(edgeCounts?.videos ?? 0, paramVidUrls.size),
    audios: Math.max(edgeCounts?.audios ?? 0, paramAudUrls.size),
  };
}

function resolveImageTaskRefCount(
  targetNodeId: string | undefined,
  mergedParams: Record<string, unknown>,
  edgeRefCountsByTargetId: Map<string, VideoRefCounts>,
): number {
  const edgeImgs = targetNodeId ? (edgeRefCountsByTargetId.get(targetNodeId)?.images ?? 0) : 0;
  const paramUrls = new Set<string>();
  collectParamMediaUrls(mergedParams.reference_images, paramUrls);
  collectParamMediaUrls(mergedParams.reference_image_url, paramUrls);
  collectParamMediaUrls(mergedParams.image_url, paramUrls);
  return Math.max(edgeImgs, paramUrls.size);
}

function doesImageModelSupport4kForRefs(modelSpec: string, imageRefCount: number): boolean {
  const caps = getImageModelCapabilities(modelSpec);
  if (!caps.resolutions.includes('4K')) return false;
  if (isWan27ImageProModel(modelSpec) && imageRefCount > 0) return false;
  return true;
}

function resolveEffectiveImageResolutionTier(
  mergedParams: Record<string, unknown>,
): '1K' | '1.5K' | '2K' | '4K' {
  const raw = String(mergedParams.resolution ?? mergedParams.size ?? '2K')
    .trim()
    .toUpperCase();
  if (raw === '1K') return '1K';
  if (raw === '1.5K') return '1.5K';
  if (raw === '4K' || raw.includes('4K')) return '4K';
  const m = raw.match(/^(\d+)\s*[xX×*]\s*(\d+)$/);
  if (m) {
    const pixels = Number.parseInt(m[1], 10) * Number.parseInt(m[2], 10);
    if (Number.isFinite(pixels) && pixels > 4_624_220) return '4K';
    if (Number.isFinite(pixels) && pixels <= 1_150_000) return '1K';
  }
  return '2K';
}

function buildClampedCandidateImageParams(
  mergedParams: Record<string, unknown>,
  candidateModelId: string,
  refImageCount = 0,
): Record<string, unknown> {
  const curTier = resolveEffectiveImageResolutionTier(mergedParams);
  let clampedCandRes = clampImageResolutionForModel(curTier, candidateModelId, '2K');
  if (
    clampedCandRes === '4K' &&
    !doesImageModelSupport4kForRefs(candidateModelId, refImageCount)
  ) {
    clampedCandRes = '2K';
  }
  return {
    ...mergedParams,
    size: clampedCandRes,
    resolution: clampedCandRes,
  };
}

function resolveNextCompatibleImageModel(
  currentModel: string,
  refImageCount: number,
  mergedParams: Record<string, unknown>,
  providerStatus: ProviderRuntimeStatus,
  switchOpts?: { prompt?: string; sourceMimeType?: string },
): { nextModel: string | null; skippedReasons: string[] } {
  const canonical = resolveCanonicalNodeModel('image', currentModel);
  const startIdx = IMAGE_MODELS.findIndex((m) => m.id === canonical);
  const baseIdx = startIdx >= 0 ? startIdx : 0;
  const skippedReasons: string[] = [];
  for (let offset = 1; offset < IMAGE_MODELS.length; offset += 1) {
    const candidate = IMAGE_MODELS[(baseIdx + offset) % IMAGE_MODELS.length];
    if (
      providerStatus.loaded &&
      !isNodeModelProviderConfigured('image', candidate.id, providerStatus)
    ) {
      const hint =
        getMissingProviderHintForNodeModel('image', candidate.id) || labelFor("未配置对应厂商 API Key");
      if (!skippedReasons.includes(hint)) skippedReasons.push(hint);
      continue;
    }
    const blockReason = getImageModelSwitchBlockReason(
      candidate.id,
      buildClampedCandidateImageParams(mergedParams, candidate.id, refImageCount),
      refImageCount,
      switchOpts,
    );
    if (!blockReason) {
      return { nextModel: candidate.id, skippedReasons };
    }
    if (!skippedReasons.includes(blockReason)) skippedReasons.push(blockReason);
  }
  return { nextModel: null, skippedReasons };
}

function resolveNextCompatibleVideoModel(
  currentModel: string,
  refCounts: VideoRefCounts,
  mergedParams: Record<string, unknown>,
  providerStatus: ProviderRuntimeStatus,
  switchOpts?: VideoModelSwitchOptions,
): { nextModel: string | null; skippedReasons: string[] } {
  const canonical = resolveCanonicalNodeModel('video', currentModel);
  const startIdx = VIDEO_MODELS.findIndex((m) => m.id === canonical);
  const baseIdx = startIdx >= 0 ? startIdx : 0;
  const skippedReasons: string[] = [];
  for (let offset = 1; offset < VIDEO_MODELS.length; offset += 1) {
    const candidate = VIDEO_MODELS[(baseIdx + offset) % VIDEO_MODELS.length];
    if (
      providerStatus.loaded &&
      !isNodeModelProviderConfigured('video', candidate.id, providerStatus)
    ) {
      const hint =
        getMissingProviderHintForNodeModel('video', candidate.id) || labelFor("未配置对应厂商 API Key");
      if (!skippedReasons.includes(hint)) skippedReasons.push(hint);
      continue;
    }
    const blockReason = getVideoModelSwitchBlockReason(
      candidate.id,
      refCounts,
      mergedParams,
      switchOpts,
    );
    if (!blockReason) {
      return { nextModel: candidate.id, skippedReasons };
    }
    if (!skippedReasons.includes(blockReason)) skippedReasons.push(blockReason);
  }
  return { nextModel: null, skippedReasons };
}

function resolveNextCompatibleTextModel(
  currentModel: string,
  textRefs: { hasImageRef?: boolean; hasVideoRef?: boolean; hasAudioRef?: boolean },
  providerStatus: ProviderRuntimeStatus,
): { nextModel: string | null; skippedReasons: string[] } {
  const canonical = resolveCanonicalNodeModel('text', currentModel);
  const startIdx = TEXT_MODELS.findIndex((m) => m.id === canonical);
  const baseIdx = startIdx >= 0 ? startIdx : 0;
  const skippedReasons: string[] = [];
  for (let offset = 1; offset < TEXT_MODELS.length; offset += 1) {
    const candidate = TEXT_MODELS[(baseIdx + offset) % TEXT_MODELS.length];
    const compatReason = getTextModelSwitchBlockReason(candidate.id, textRefs, providerStatus);
    if (compatReason) {
      if (!skippedReasons.includes(compatReason)) skippedReasons.push(compatReason);
      continue;
    }
    if (
      providerStatus.loaded &&
      !isNodeModelProviderConfigured('text', candidate.id, providerStatus)
    ) {
      const hint =
        getMissingProviderHintForNodeModel('text', candidate.id) || labelFor("未配置对应厂商 API Key");
      if (!skippedReasons.includes(hint)) skippedReasons.push(hint);
      continue;
    }
    return { nextModel: candidate.id, skippedReasons };
  }
  return { nextModel: null, skippedReasons };
}

// A click updates the shared task list before the approval card re-renders.
// Price against live edges without copying billing metadata into the saved patch.
function estimateEditedTask(
  task: TaskBoardItem,
  modality: NodeModality,
  model: string,
  params: Record<string, unknown>,
): number {
  if (modality === 'video' && task.targetNodeId) {
    const { nodes, edges } = useCanvasStore.getState();
    const quote = approvalReferences(nodes, edges).videoQuoteByTargetId.get(task.targetNodeId);
    if (quote) return estimateGenerationCostCny(modality, model, { ...params, ...quote });
  }
  return estimateGenerationCostCny(modality, model, params);
}

function applyTaskModelSwitch(
  task: TaskBoardItem,
  modality: 'image' | 'video' | 'audio' | 'text',
  nextModel: string,
  mergedParams: Record<string, unknown>,
  options?: {
    imageRefCount?: number;
    previewOnly?: boolean;
    onRecordParamOverride?: (
      taskId: string,
      updates: Record<string, unknown>,
      deletions?: string[],
    ) => void;
  },
) {
  const canonicalNext = resolveCanonicalNodeModel(modality, nextModel);
  const curNode = task.targetNodeId
    ? useCanvasStore
        .getState()
        .nodes.find((n) => n.id === task.targetNodeId && n.type === 'mediaNode')
    : undefined;

  let nextPromptPatch: string | undefined;
  let promptSwitchAction = 'unchanged';
  let prevCurrentPrompt = '';
  const paramUpdates: Record<string, unknown> = {};
  const paramDeletions: string[] = [];

  if (modality === 'image') {
    const rawSize = typeof mergedParams.size === 'string' ? mergedParams.size.trim() : '';
    const rawResolution =
      typeof mergedParams.resolution === 'string' ? mergedParams.resolution.trim() : '';
    if (rawSize || rawResolution) {
      const curTier = resolveEffectiveImageResolutionTier(mergedParams);
      let clampedRes = clampImageResolutionForModel(curTier, canonicalNext, '2K');
      if (
        clampedRes === '4K' &&
        !doesImageModelSupport4kForRefs(canonicalNext, options?.imageRefCount ?? 0)
      ) {
        clampedRes = '2K';
      }
      if (
        clampedRes &&
        (rawSize !== clampedRes || rawResolution !== clampedRes)
      ) {
        paramUpdates.resolution = clampedRes;
        paramUpdates.size = clampedRes;
      }
    }
  } else if (modality === 'video') {
    const rawRes =
      typeof mergedParams.resolution === 'string' ? mergedParams.resolution.trim() : '';
    let effectiveRes = rawRes;
    if (rawRes) {
      const clampedRes = clampVideoResolutionForModel(rawRes, canonicalNext);
      effectiveRes = clampedRes;
      if (clampedRes && clampedRes !== rawRes) {
        paramUpdates.resolution = clampedRes;
      }
    }
    if (
      mergedParams.duration !== undefined &&
      mergedParams.duration !== null &&
      String(mergedParams.duration).trim() !== ''
    ) {
      const clampedDur = clampVideoDurationForModel(
        mergedParams.duration,
        canonicalNext,
        effectiveRes || undefined,
      );
      if (Number.isFinite(clampedDur) && clampedDur !== mergedParams.duration) {
        paramUpdates.duration = clampedDur;
      }
    }
    if (typeof mergedParams.aspect_ratio === 'string' && mergedParams.aspect_ratio.trim()) {
      const rawAr = mergedParams.aspect_ratio.trim();
      const clampedAr = clampVideoRatioForModel(rawAr, canonicalNext);
      if (clampedAr !== rawAr) {
        paramUpdates.aspect_ratio = clampedAr;
      }
    }
    if (typeof mergedParams.ratio === 'string' && mergedParams.ratio.trim()) {
      const rawR = mergedParams.ratio.trim();
      const clampedR = clampVideoRatioForModel(rawR, canonicalNext);
      if (clampedR !== rawR) {
        paramUpdates.ratio = clampedR;
      }
    }
    if (isKlingVideoModel(canonicalNext) && !isKling45VideoModel(canonicalNext)) {
      const nextKlingMode = effectiveRes.toLowerCase() === '1080p' ? 'pro' : 'std';
      if (mergedParams.kling_mode !== nextKlingMode) {
        paramUpdates.kling_mode = nextKlingMode;
      }
    } else if (
      'kling_mode' in mergedParams ||
      (curNode?.type === 'mediaNode' && 'kling_mode' in (curNode.data.params ?? {}))
    ) {
      paramDeletions.push('kling_mode');
    }
  } else if (modality === 'audio') {
    const currentPrompt = approvalPrompt(task, mergedParams,
      curNode?.type === 'mediaNode' ? curNode.data.prompt : undefined);
    prevCurrentPrompt = currentPrompt;

    const rawTaskType = String(mergedParams.audio_task_type ?? '').trim().toLowerCase();
    const rawPurposeVal = String(mergedParams.purpose ?? '').trim().toLowerCase();
    const effPurpose = isMiniMaxMusicModel(canonicalNext)
      ? 'music'
      : rawTaskType && rawTaskType !== 'generate'
        ? rawTaskType
        : rawPurposeVal || rawTaskType || 'voice';

    const promptSwitch = resolveAudioPromptForModelSwitch(
      task.targetNodeId || task.id,
      canonicalNext,
      effPurpose,
      currentPrompt,
    );
    promptSwitchAction = String(promptSwitch.action);
    if (
      promptSwitchAction !== 'unchanged' ||
      (currentPrompt && promptSwitch.nextPrompt !== currentPrompt)
    ) {
      nextPromptPatch = promptSwitch.nextPrompt;
    }

    const prevModel = curNode?.type === 'mediaNode' ? curNode.data.model ?? task.modelSpec : task.modelSpec;
    const nextIsVc = isVoiceCloneAudioModel(canonicalNext);
    const nextIsIcl = isVolcengineIcl20Model(canonicalNext);
    const nextIsCosyVc = isCosyVoiceAudioModel(canonicalNext);
    const nextIsQwenVc = isQwen3TtsVcModel(canonicalNext);
    const nextIsSeed15 = isSeedAudio15Model(canonicalNext);
    const nextIsMiniMaxSpeech = isMiniMaxSpeechModel(canonicalNext);
    const nextIsMiniMaxMusic = isMiniMaxMusicModel(canonicalNext);
    const existingNodeParams =
      curNode && curNode.type === 'mediaNode' ? (curNode.data.params ?? {}) : {};
    const hasParamKey = (k: string) => k in mergedParams || k in existingNodeParams;
    const addParamDeletion = (k: string) => {
      if (!paramDeletions.includes(k)) {
        paramDeletions.push(k);
      }
    };

    if (!nextIsVc) {
      for (const k of ['voice_clone_id', 'speaker_id', 'voice_reference_audio_url'] as const) {
        if (hasParamKey(k)) addParamDeletion(k);
      }
    } else if (!nextIsIcl && hasParamKey('speaker_id')) {
      addParamDeletion('speaker_id');
    }

    for (const vk of ['voice_id', 'voice_type', 'voice', 'speaker'] as const) {
      const rawVoice = String(mergedParams[vk] ?? existingNodeParams[vk] ?? '').trim();
      if (!rawVoice) continue;
      const lowVoice = rawVoice.toLowerCase();
      const presetProvider = getVoicePresetProvider(rawVoice);
      const isBuiltinPreset =
        Boolean(presetProvider) || ALL_AUDIO_VOICE_OPTIONS.some((o) => o.id === rawVoice);
      const isPrivateCloneVoice =
        rawVoice.startsWith('vcl_') ||
        rawVoice.startsWith('S_') ||
        lowVoice.startsWith('cosyvoice-') ||
        lowVoice.startsWith('qwen-tts-vc-') ||
        lowVoice.startsWith('qwen3-tts-vc-');
      const isCustomSpeakerUri =
        lowVoice.startsWith('speaker://') || lowVoice.startsWith('file://');

      if (!nextIsVc) {
        if (
          isPrivateCloneVoice ||
          (!nextIsSeed15 && isCustomSpeakerUri) ||
          shouldResetPresetVoice(rawVoice, prevModel, canonicalNext) ||
          (presetProvider && nextIsMiniMaxMusic)
        ) {
          addParamDeletion(vk);
        }
      } else {
        const crossVcIncompatible =
          isBuiltinPreset ||
          lowVoice === 'auto' ||
          isCustomSpeakerUri ||
          (lowVoice.startsWith('cosyvoice-') && !nextIsCosyVc) ||
          ((lowVoice.startsWith('qwen-tts-vc-') || lowVoice.startsWith('qwen3-tts-vc-')) &&
            !nextIsQwenVc) ||
          (rawVoice.startsWith('S_') && !nextIsIcl);
        if (crossVcIncompatible) {
          addParamDeletion(vk);
        }
      }
    }

    const rawFormat = String(mergedParams.format ?? existingNodeParams.format ?? '')
      .trim()
      .toLowerCase();
    if (rawFormat) {
      if (nextIsQwenVc && rawFormat !== 'wav') {
        paramUpdates.format = 'wav';
      } else if (nextIsMiniMaxMusic && rawFormat !== 'mp3') {
        paramUpdates.format = 'mp3';
      } else if ((nextIsCosyVc || nextIsMiniMaxSpeech) && rawFormat === 'ogg_opus') {
        paramUpdates.format = 'wav';
      }
    }

    if (!nextIsMiniMaxSpeech && hasParamKey('emotion')) {
      addParamDeletion('emotion');
    }
    if (!nextIsMiniMaxMusic) {
      if (hasParamKey('lyrics')) addParamDeletion('lyrics');
      if (hasParamKey('is_instrumental')) addParamDeletion('is_instrumental');
    }
  }

  const nextMergedParams: Record<string, unknown> = {
    ...mergedParams,
    ...paramUpdates,
  };
  for (const dk of paramDeletions) {
    delete nextMergedParams[dk];
  }

  const pricedText = nextPromptPatch ?? prevCurrentPrompt;
  const pricingParams = modality === 'audio' && pricedText
    ? { ...nextMergedParams, prompt: pricedText, text: pricedText }
    : nextMergedParams;

  const hasParamAdjustments =
    Object.keys(paramUpdates).length > 0 || paramDeletions.length > 0;

  const nextEst =
    modality === 'text'
      ? (task.estimatedCny ?? 0)
      : estimateEditedTask(task, modality, canonicalNext, pricingParams);
  if (options?.previewOnly) return { model: canonicalNext, params: nextMergedParams, estimatedCny: nextEst };
  const taskPatch: Partial<TaskBoardItem> & Record<string, unknown> = {
    modelSpec: canonicalNext,
    estimatedCny: nextEst,
  };

  if (nextPromptPatch !== undefined || hasParamAdjustments) {
    if (nextPromptPatch !== undefined) {
      const taskRec = task as unknown as Record<string, unknown>;
      if (typeof taskRec.prompt === 'string') {
        taskPatch.prompt = nextPromptPatch;
      }
      const prevNodePrompt =
        curNode && curNode.type === 'mediaNode' ? String(curNode.data.prompt ?? '').trim() : '';
      if (
        typeof taskRec.summary === 'string' &&
        ((prevNodePrompt && taskRec.summary.trim() === prevNodePrompt) ||
          (prevCurrentPrompt && taskRec.summary.trim() === prevCurrentPrompt))
      ) {
        taskPatch.summary = nextPromptPatch;
      }
    }
    const baseTaskParams = { ...(task.params ?? {}) };
    Object.assign(baseTaskParams, paramUpdates);
    for (const dk of paramDeletions) {
      delete baseTaskParams[dk];
    }
    if (nextPromptPatch !== undefined && ('prompt' in baseTaskParams || 'text' in baseTaskParams)) {
      if ('prompt' in baseTaskParams) baseTaskParams.prompt = nextPromptPatch;
      if ('text' in baseTaskParams) baseTaskParams.text = nextPromptPatch;
    }
    if (hasParamAdjustments || task.params) {
      taskPatch.params = baseTaskParams;
    }
  }
  if (hasParamAdjustments && options?.onRecordParamOverride) {
    options.onRecordParamOverride(task.id, paramUpdates, paramDeletions);
  }
  useRuntimeStore.getState().updateTaskBoardItem(task.id, taskPatch);

  if (task.targetNodeId) {
    const existingNodeParams =
      curNode && curNode.type === 'mediaNode' ? (curNode.data.params ?? {}) : undefined;
    let patchedNodeParams: Record<string, unknown> | undefined;
    if (hasParamAdjustments || (nextPromptPatch !== undefined && existingNodeParams)) {
      patchedNodeParams = { ...(existingNodeParams ?? {}) };
      Object.assign(patchedNodeParams, paramUpdates);
      for (const dk of paramDeletions) {
        delete patchedNodeParams[dk];
      }
      if (nextPromptPatch !== undefined) {
        if ('prompt' in patchedNodeParams) patchedNodeParams.prompt = nextPromptPatch;
        if ('text' in patchedNodeParams) patchedNodeParams.text = nextPromptPatch;
      }
    }
    useCanvasStore.getState().updateNodeData(task.targetNodeId, {
      model: canonicalNext,
      ...(nextPromptPatch !== undefined ? { prompt: nextPromptPatch } : {}),
      ...(patchedNodeParams !== undefined ? { params: patchedNodeParams } : {}),
    });
  }

  if (promptSwitchAction === 'extracted') {
    useRuntimeStore
      .getState()
      .showToast('已自动剥离导演指令，仅保留待朗读纯台词', 'info');
  } else if (promptSwitchAction === 'restored') {
    useRuntimeStore.getState().showToast('已恢复原导演提示词', 'info');
  } else if (promptSwitchAction === 'sanitized') {
    useRuntimeStore
      .getState()
      .showToast('已自动清理跨厂商专属语气标记', 'info');
  }
}

function applyTaskParamPatch(
  task: TaskBoardItem,
  modality: 'image' | 'video' | 'audio',
  modelSpec: string,
  mergedParams: Record<string, unknown>,
  patch: Record<string, unknown>,
) {
  const nextParams = { ...mergedParams, ...patch };
  const nextEst = estimateEditedTask(task, modality, modelSpec, nextParams);
  useRuntimeStore.getState().updateTaskBoardItem(task.id, {
    params: nextParams,
    estimatedCny: nextEst,
  });
  if (task.targetNodeId) {
    const curNode = useCanvasStore
      .getState()
      .nodes.find((n) => n.id === task.targetNodeId && n.type === 'mediaNode');
    const existingNodeParams =
      curNode && curNode.type === 'mediaNode' ? (curNode.data.params ?? {}) : {};
    useCanvasStore.getState().updateNodeData(task.targetNodeId, {
      params: { ...existingNodeParams, ...patch },
    });
  }
}

function persistIclOverwriteConfirmIfNeeded(
  task: TaskBoardItem,
  modality: NodeModality,
  modelSpec: string,
  mergedParams: Record<string, unknown>,
  audioInputEdgeCount: number,
) {
  if (modality !== 'audio' || !isVolcengineIcl20Model(modelSpec)) return;
  const paramAudioRefs = Math.max(
    countParamMediaUrls(mergedParams.reference_audios),
    countParamMediaUrls(mergedParams.reference_audio_urls),
    countParamMediaUrls(mergedParams.reference_audio_url),
    countParamMediaUrls(mergedParams.voice_reference_audio_url),
  );
  if (Math.max(audioInputEdgeCount, paramAudioRefs) <= 0) return;
  const curNode = task.targetNodeId
    ? useCanvasStore
        .getState()
        .nodes.find((n) => n.id === task.targetNodeId && n.type === 'mediaNode')
    : undefined;
  const nodeAlreadyConfirmed = Boolean(
    curNode && curNode.type === 'mediaNode' && curNode.data.params?.confirm_overwrite === true,
  );
  if (mergedParams.confirm_overwrite === true && (!task.targetNodeId || nodeAlreadyConfirmed)) {
    return;
  }
  applyTaskParamPatch(task, 'audio', modelSpec, mergedParams, {
    confirm_overwrite: true,
  });
}

interface ApprovalTaskItemCardProps {
  videoHint?: string;
  task: TaskBoardItem;
  resolvedModality: NodeModality;
  effectiveModelSpec: string;
  mergedParams: Record<string, unknown>;
  effectiveEstCny: number;
  imageSwitchOpts?: { prompt?: string; sourceMimeType?: string };
  videoSwitchOpts?: VideoModelSwitchOptions;
  effectivePrompt?: string;
  hasKnownEmptyPrompt?: boolean;
  isLocked: boolean;
  isCascaded: boolean;
  isChecked: boolean;
  readOnly: boolean;
  isBusy: boolean;
  hasVideoInputEdge: boolean;
  hasImageInputEdge: boolean;
  audioInputEdgeCount: number;
  upstreamRefCountsByTargetId: Map<string, VideoRefCounts>;
  activeCharacterCards: readonly CharacterCardItem[];
  providerStatus: ProviderRuntimeStatus;
  settingsOpen: boolean;
  onToggleTask: (taskId: string) => void;
  onToggleSettings: (taskId: string) => void;
  onFocusNode?: (nodeId: string) => void;
  onRecordParamOverride?: (
    taskId: string,
    updates: Record<string, unknown>,
    deletions?: string[],
  ) => void;
  onPatchTaskParams?: (
    task: TaskBoardItem,
    modality: 'image' | 'video' | 'audio',
    modelSpec: string,
    mergedParams: Record<string, unknown>,
    patch: Record<string, unknown>,
  ) => void;
}

const ApprovalTaskItemCard = memo(function ApprovalTaskItemCard({
  videoHint,
  task,
  resolvedModality,
  effectiveModelSpec,
  mergedParams,
  effectiveEstCny,
  imageSwitchOpts,
  videoSwitchOpts,
  effectivePrompt,
  hasKnownEmptyPrompt,
  isLocked,
  isCascaded,
  isChecked,
  readOnly,
  isBusy,
  hasVideoInputEdge,
  hasImageInputEdge,
  audioInputEdgeCount,
  upstreamRefCountsByTargetId,
  activeCharacterCards,
  providerStatus,
  settingsOpen,
  onToggleTask,
  onToggleSettings,
  onFocusNode,
  onRecordParamOverride,
  onPatchTaskParams,
}: ApprovalTaskItemCardProps) {
  const copy = useCopy();
  const handleOpenMissingProviderSettings = (hint?: string | null) => {
    onToggleSettings(task.id);
    const rt = useRuntimeStore.getState();
    if (hint) {
      rt.showToast(hint, 'info');
    }
    rt.openSettingsModal(true, 'providers');
  };
  const audioCompat =
    resolvedModality === 'audio'
      ? resolveCompatibleAudioModels(
          {
            modelSpec: effectiveModelSpec,
            mergedParams,
            hasVideoInputEdge,
            hasImageInputEdge,
            audioInputEdgeCount,
            effectivePrompt,
            hasKnownEmptyPrompt,
          },
          providerStatus,
        )
      : null;

  const imageRefCount =
    resolvedModality === 'image'
      ? resolveImageTaskRefCount(task.targetNodeId, mergedParams, upstreamRefCountsByTargetId)
      : 0;
  const imageCycleCheck =
    resolvedModality === 'image'
      ? resolveNextCompatibleImageModel(
          effectiveModelSpec,
          imageRefCount,
          mergedParams,
          providerStatus,
          imageSwitchOpts,
        )
      : null;
  const imageSwitchBlocked =
    resolvedModality === 'image' && imageCycleCheck !== null && imageCycleCheck.nextModel === null;

  const videoRefCounts =
    resolvedModality === 'video'
      ? resolveVideoTaskRefCounts(task.targetNodeId, mergedParams, upstreamRefCountsByTargetId, {
          prompt: effectivePrompt,
          activeCharacterCards,
        })
      : { images: 0, videos: 0, audios: 0 };
  const videoCycleCheck =
    resolvedModality === 'video'
      ? resolveNextCompatibleVideoModel(
          effectiveModelSpec,
          videoRefCounts,
          mergedParams,
          providerStatus,
          videoSwitchOpts,
        )
      : null;
  const videoSwitchBlocked =
    resolvedModality === 'video' && videoCycleCheck !== null && videoCycleCheck.nextModel === null;

  const textMediaRefs =
    resolvedModality === 'text'
      ? {
          hasImageRef:
            hasImageInputEdge ||
            countParamMediaUrls(mergedParams.reference_images) > 0 ||
            countParamMediaUrls(mergedParams.reference_image_url) > 0 ||
            countParamMediaUrls(mergedParams.image_url) > 0,
          hasVideoRef:
            hasVideoInputEdge ||
            countParamMediaUrls(mergedParams.reference_videos) > 0 ||
            countParamMediaUrls(mergedParams.reference_video_url) > 0,
          hasAudioRef:
            audioInputEdgeCount > 0 ||
            countParamMediaUrls(mergedParams.reference_audios) > 0 ||
            countParamMediaUrls(mergedParams.reference_audio_urls) > 0 ||
            countParamMediaUrls(mergedParams.reference_audio_url) > 0,
        }
      : { hasImageRef: false, hasVideoRef: false, hasAudioRef: false };
  const textCycleCheck =
    resolvedModality === 'text'
      ? resolveNextCompatibleTextModel(effectiveModelSpec, textMediaRefs, providerStatus)
      : null;
  const textHasAnyMenuChoices =
    resolvedModality === 'text' &&
    TEXT_MODELS.some(
      (m) =>
        m.id !== effectiveModelSpec &&
        !getTextModelSwitchBlockReason(m.id, textMediaRefs, providerStatus),
    );
  const textSwitchBlocked =
    resolvedModality === 'text' &&
    textCycleCheck !== null &&
    textCycleCheck.nextModel === null &&
    !textHasAnyMenuChoices;

  const audioHasSelectableAlt = Boolean(
    audioCompat &&
      audioCompat.selectableOptions.some((o) => o.id !== effectiveModelSpec),
  );
  const audioHasAnyMenuChoices = Boolean(
    audioCompat && audioCompat.compatibleOptions.length > 1,
  );

  const canSwitchRowModel =
    !readOnly &&
    !isBusy &&
    !isLocked &&
    ((resolvedModality === 'image' && !imageSwitchBlocked) ||
      (resolvedModality === 'video' && !videoSwitchBlocked) ||
      (resolvedModality === 'text' && !textSwitchBlocked) ||
      (resolvedModality === 'audio' && (audioHasSelectableAlt || audioHasAnyMenuChoices)));

  const rowIsFlash = isFlashNodeModel(resolvedModality, effectiveModelSpec);
  const shortModelLabel =
    resolvedModality === 'image' ||
    resolvedModality === 'video' ||
    resolvedModality === 'audio' ||
    resolvedModality === 'text'
      ? getShortNodeModelLabel(resolvedModality, effectiveModelSpec)
      : '';
  const ModIcon = getModalityIcon(resolvedModality);
  const checkboxDisabled = readOnly || isBusy || isLocked || isCascaded;

  const showIclOverwriteWarning = Boolean(
    resolvedModality === 'audio' &&
      isVolcengineIcl20Model(effectiveModelSpec) &&
      audioCompat?.hasAudioRef,
  );
  const showHailuoFastNoImageWarning = Boolean(
    resolvedModality === 'video' &&
      isMiniMaxHailuo23FastModel(effectiveModelSpec) &&
      videoRefCounts.images === 0,
  );
  const isSeed15WithVideoRef = Boolean(
    resolvedModality === 'audio' &&
      isSeedAudio15Model(effectiveModelSpec) &&
      audioCompat?.hasVideoRef,
  );
  const includeVideoEnabled =
    mergedParams.include_video !== undefined
      ? Boolean(mergedParams.include_video)
      : audioCompat?.effPurpose === 'dubbing';

  const subtleAudioTag = (() => {
    if (resolvedModality !== 'audio' || !audioCompat || showIclOverwriteWarning) return null;
    if (isVoiceCloneAudioModel(effectiveModelSpec)) {
      return audioCompat.hasAudioRef ? '参考音复刻' : '已绑定复刻音色';
    }
    if (isSeed15WithVideoRef) {
      return includeVideoEnabled ? '含配音视频' : '仅输出纯音频';
    }
    if (audioCompat.hasAudioRef) {
      return `参考音 ×${audioCompat.audioRefCount}`;
    }
    return null;
  })();

  const handleCycleModel = (e: React.MouseEvent) => {
    e.stopPropagation();
    if (resolvedModality === 'audio' || resolvedModality === 'text') {
      // Open inline selector drawer so user sees compatible models & any unconfigured provider badges
      onToggleSettings(task.id);
      return;
    }
    if (resolvedModality !== 'image' && resolvedModality !== 'video') return;
    const nextM =
      resolvedModality === 'image' ? imageCycleCheck?.nextModel : videoCycleCheck?.nextModel;
    if (!nextM) return;
    applyTaskModelSwitch(task, resolvedModality, nextM, mergedParams, {
      imageRefCount,
      onRecordParamOverride,
    });
  };

  const supportsImage4kToggle =
    resolvedModality === 'image' &&
    doesImageModelSupport4kForRefs(effectiveModelSpec, imageRefCount);
  const currentImageResTier =
    resolvedModality === 'image' ? resolveEffectiveImageResolutionTier(mergedParams) : '2K';
  const isImage4kActive = currentImageResTier === '4K';

  const canOpenSettings =
    !readOnly &&
    !isBusy &&
    !isLocked &&
    (resolvedModality === 'audio' ||
      resolvedModality === 'image' ||
      resolvedModality === 'video' ||
      resolvedModality === 'text');

  const isWan22S2v =
    resolvedModality === 'video' && isWan22S2vModel(effectiveModelSpec);
  const metaHints: string[] = [];
  if (!isWan22S2v) {
    if (typeof mergedParams.aspect_ratio === 'string' && mergedParams.aspect_ratio.trim()) {
      metaHints.push(mergedParams.aspect_ratio.trim());
    } else if (typeof mergedParams.ratio === 'string' && mergedParams.ratio.trim()) {
      metaHints.push(mergedParams.ratio.trim());
    }
  }
  if (typeof mergedParams.resolution === 'string' && mergedParams.resolution.trim()) {
    const rawR = mergedParams.resolution.trim();
    metaHints.push(rawR === '2k' || rawR === '4k' ? rawR.toUpperCase() : rawR);
  }
  if (!isWan22S2v && typeof mergedParams.duration === 'number' && mergedParams.duration > 0) {
    metaHints.push(`${mergedParams.duration}s`);
  }
  if (isWan22S2v) {
    metaHints.push('音画口型直驱');
  }
  if (resolvedModality === 'audio' && audioCompat) {
    const pLabel: Record<ResolvedAudioCompatibility['effPurpose'], string> = {
      voice: '配音',
      music: '配乐',
      sfx: '音效',
      separate: '分轨',
      dubbing: '视频翻配',
    };
    metaHints.push(pLabel[audioCompat.effPurpose]);
  }

  const hasBailianHeavyVideoRef =
    resolvedModality === 'video' &&
    (isHappyWanVideoModel(effectiveModelSpec) || isWan30VideoModel(effectiveModelSpec)) &&
    (videoRefCounts.audios > 0 ||
      audioInputEdgeCount > 0 ||
      videoRefCounts.videos > 0 ||
      hasVideoInputEdge ||
      videoRefCounts.images + videoRefCounts.videos + videoRefCounts.audios > 1 ||
      countParamMediaUrls(mergedParams.audio_url) > 0 ||
      countParamMediaUrls(mergedParams.driving_audio_url) > 0);
  const isHighCostItem = effectiveEstCny > HIGH_COST_APPROVAL_THRESHOLD_CNY;

  const targetThumbUrl = (() => {
    if (!task.targetNodeId) return '';
    const nd = useCanvasStore
      .getState()
      .nodes.find((n) => n.id === task.targetNodeId && n.type === 'mediaNode');
    if (!nd || nd.type !== 'mediaNode') return '';
    if (nd.data.modality !== 'image' && nd.data.modality !== 'video') return '';
    return nd.data.output?.thumbnail_url || nd.data.output?.url || '';
  })();
  const canFocusTarget = Boolean(task.targetNodeId && onFocusNode);

  return (
    <div
      className={`rounded-[8px] border px-2.5 py-2 transition-colors ${
        isChecked
          ? 'border-line bg-panel text-fg hover:border-line-strong'
          : 'border-line/70 bg-control/60 text-fg-muted'
      }`}
    >
      {/* Line 1: [checkbox] [thumbnail/modality icon + clickable node title] */}
      <div className="flex items-start gap-2">
        <button
          type="button"
          role="checkbox"
          aria-checked={isChecked}
          disabled={checkboxDisabled}
          onClick={(e) => {
            e.stopPropagation();
            onToggleTask(task.id);
          }}
          className={`mt-0.5 flex h-4 w-4 shrink-0 items-center justify-center rounded-[4px] border transition-colors ${
            isChecked
              ? 'border-accent bg-accent text-accent-fg'
              : 'border-line-strong bg-control text-transparent'
          } ${checkboxDisabled ? 'opacity-50 cursor-not-allowed' : 'cursor-pointer'}`}
        >
          <Check className="h-3 w-3" strokeWidth={2.5} />
        </button>

        {canFocusTarget ? (
          <button
            type="button"
            title={`定位并检视节点：${task.title}`}
            onClick={() => onFocusNode!(task.targetNodeId!)}
            className="group/apfocus flex min-w-0 flex-1 items-start gap-2 text-left cursor-pointer"
          >
            <span className="mt-0.2 flex h-5 w-5 shrink-0 items-center justify-center overflow-hidden rounded-[5px] bg-control ring-line transition-shadow group-hover/apfocus:ring-1">
              {targetThumbUrl &&
              /\.(png|jpe?g|webp|gif|svg)(\?|$)/i.test(targetThumbUrl) ? (
                <img
                  src={targetThumbUrl}
                  alt=""
                  className="h-full w-full object-cover"
                />
              ) : (
                <ModIcon className="h-3 w-3 text-fg-muted group-hover/apfocus:text-accent" strokeWidth={1.75} />
              )}
            </span>

            <span
              className={`min-w-0 flex-1 line-clamp-2 break-words text-[12.5px] leading-snug transition-colors group-hover/apfocus:text-accent ${
                isChecked ? 'font-medium text-fg' : 'line-through opacity-75'
              }`}
            >
              {task.title}
            </span>
          </button>
        ) : (
          <>
            <span className="mt-0.2 flex h-5 w-5 shrink-0 items-center justify-center rounded-[5px] bg-control">
              <ModIcon className="h-3 w-3 text-fg-muted" strokeWidth={1.75} />
            </span>

            <span
              title={task.title}
              className={`min-w-0 flex-1 line-clamp-2 break-words text-[12.5px] leading-snug ${
                isChecked ? 'font-medium text-fg' : 'line-through opacity-75'
              }`}
            >
              {task.title}
            </span>
          </>
        )}
      </div>

      {/* Line 2: [model selector/cycle pill] [ref-voice / ICL warning tag] [cost] [gear] [focus] */}
      <div className="mt-1.5 flex flex-wrap items-center justify-between gap-1.5 pl-6">
        <div className="flex min-w-0 flex-wrap items-center gap-1.5">
          {isLocked && (
            <span className="inline-flex items-center gap-0.5 rounded-[5px] border border-line bg-control px-1.5 py-0.5 text-[10px] font-medium text-fg-faint">
              <Lock className="h-2.5 w-2.5" strokeWidth={1.75} />
              <span>{labelFor("已锁定")}</span>
            </span>
          )}
          {!isLocked && isCascaded && (
            <span className="rounded-[5px] border border-warn/30 bg-warn/12 px-1.5 py-0.5 text-[10px] font-medium text-warn">
              {labelFor("随上游一并跳过")}
            </span>
          )}
          {shortModelLabel &&
            (canSwitchRowModel ? (
              <button
                type="button"
                title={
                  resolvedModality === 'audio'
                    ? '点击选择兼容音频模型（按当前用途、上游参考及已配置服务筛选）'
                    : resolvedModality === 'text'
                      ? labelFor("点击切换文本推理模型")
                      : resolvedModality === 'image' &&
                          imageCycleCheck &&
                          imageCycleCheck.skippedReasons.length > 0
                        ? `点击切换兼容模型（已自动跳过：${imageCycleCheck.skippedReasons.join('；')}）`
                        : resolvedModality === 'video' &&
                            videoCycleCheck &&
                            videoCycleCheck.skippedReasons.length > 0
                          ? `点击切换兼容模型（已自动跳过：${videoCycleCheck.skippedReasons.join('；')}）`
                          : labelFor("点击循环切换该节点生成模型")
                }
                onClick={handleCycleModel}
                className={`inline-flex items-center gap-1 rounded-[5px] border px-1.5 py-0.5 text-[10.5px] font-medium transition-colors cursor-pointer ${
                  rowIsFlash
                    ? 'border-ok/35 bg-ok/10 text-ok hover:bg-ok/18'
                    : 'border-line bg-control text-fg-muted hover:border-line-strong hover:text-fg'
                }`}
              >
                {rowIsFlash && <Zap className="h-2.5 w-2.5 shrink-0" strokeWidth={2} />}
                <span>{shortModelLabel}</span>
                {(resolvedModality === 'audio' || resolvedModality === 'text') && (
                  <ChevronDown className="h-2.5 w-2.5 shrink-0 opacity-75" strokeWidth={2} />
                )}
              </button>
            ) : (
              <span
                title={
                  resolvedModality === 'audio' && audioCompat
                    ? audioCompat.options
                        .filter((o) => !o.compatible && o.incompatReason)
                        .map((o) => `${o.shortLabel}: ${o.incompatReason}`)
                        .slice(0, 2)
                        .join('；') || labelFor("当前任务无其他兼容模型")
                    : imageSwitchBlocked && imageCycleCheck
                      ? `暂无其他可用模型：${imageCycleCheck.skippedReasons.join('；')}`
                      : videoSwitchBlocked && videoCycleCheck
                        ? `暂无其他可用模型：${videoCycleCheck.skippedReasons.join('；')}`
                        : textSwitchBlocked && textCycleCheck
                          ? `暂无其他可用模型：${textCycleCheck.skippedReasons.join('；')}`
                          : undefined
                }
                className="rounded-[5px] border border-line/70 bg-control/70 px-1.5 py-0.5 text-[10.5px] font-medium text-fg-faint"
              >
                {shortModelLabel}
              </span>
            ))}

          {supportsImage4kToggle && (
            <div
              role="group"
              aria-label={labelFor("图片分辨率切换")}
              onClick={(e) => e.stopPropagation()}
              className="inline-flex items-center rounded-[5px] border border-line bg-control p-0.5 font-mono text-[10px] tabular-nums"
            >
              {(['2K', '4K'] as const).map((resOpt) => {
                const active = resOpt === '4K' ? isImage4kActive : !isImage4kActive;
                const toggleDisabled = readOnly || isBusy || isLocked;
                return (
                  <button
                    key={resOpt}
                    type="button"
                    disabled={toggleDisabled}
                    title={resOpt === '4K' ? labelFor("切换为 4K 超清生成") : labelFor("切换为 2K 标准高清生成")}
                    onClick={(e) => {
                      e.stopPropagation();
                      if (toggleDisabled || (resOpt === '4K') === isImage4kActive) return;
                      const patch = { resolution: resOpt, size: resOpt };
                      if (onPatchTaskParams) {
                        onPatchTaskParams(task, 'image', effectiveModelSpec, mergedParams, patch);
                      } else {
                        applyTaskParamPatch(task, 'image', effectiveModelSpec, mergedParams, patch);
                      }
                    }}
                    className={`rounded-[4px] px-1.5 py-0.2 transition-colors ${
                      active
                        ? resOpt === '4K'
                          ? 'bg-accent-soft font-semibold text-accent shadow-2xs'
                          : 'bg-panel font-semibold text-fg shadow-2xs'
                        : 'text-fg-faint hover:text-fg'
                    } ${toggleDisabled ? 'opacity-50 cursor-not-allowed' : 'cursor-pointer'}`}
                  >
                    {resOpt}
                  </button>
                );
              })}
            </div>
          )}

          {subtleAudioTag && (
            <span className="inline-flex items-center gap-1 rounded-[5px] border border-accent/25 bg-accent/8 px-1.5 py-0.5 text-[10px] font-medium text-accent">
              <Mic className="h-2.5 w-2.5 shrink-0" strokeWidth={1.85} />
              <span>{subtleAudioTag}</span>
            </span>
          )}

          {hasBailianHeavyVideoRef && (
            <span
              title={`${shortModelLabel || '百炼视频'} 音频驱动/多参考视频合成通常需 3~5 分钟`}
              className="inline-flex items-center gap-1 rounded-[5px] border border-line bg-control/80 px-1.5 py-0.5 text-[10px] text-fg-faint"
            >
              <Clock className="h-2.5 w-2.5 shrink-0" strokeWidth={1.75} />
              <span>{labelFor("预计 3~5 分钟")}</span>
            </span>
          )}

          {showHailuoFastNoImageWarning && (
            <span
              title="Hailuo 2.3 Fast 仅支持首帧图生视频，当前未检测到首帧图片或关联角色卡参考图，建议补充首帧或切换为 Hailuo 2.3 标准版 / MiniMax-H3"
              className="inline-flex items-center gap-1 rounded-[5px] border border-warn/45 bg-warn/15 px-1.5 py-0.5 text-[10px] font-medium text-amber-800 dark:text-warn"
            >
              <AlertTriangle className="h-2.5 w-2.5 shrink-0" strokeWidth={2} />
              <span>{labelFor("缺少首帧图片（需补图或切换标准版）")}</span>
            </span>
          )}

          {showIclOverwriteWarning && (
            <span
              title="使用参考音频运行豆包 ICL 2.0 将覆写该 S_ 音色槽位，每个槽位总计限 10 次覆写训练"
              className="inline-flex items-center gap-1 rounded-[5px] border border-warn/45 bg-warn/15 px-1.5 py-0.5 text-[10px] font-medium text-amber-800 dark:text-warn"
            >
              <AlertTriangle className="h-2.5 w-2.5 shrink-0" strokeWidth={2} />
              <span>
                将覆写 {audioCompat?.iclSpeakerSlot || 'S_ 槽位'}（消耗 1/10 训练额度）
              </span>
            </span>
          )}
        </div>

        <div className="ml-auto flex shrink-0 items-center gap-1.5">
          {isHighCostItem && isChecked ? (
            <span
              title={copy(`单次生成预计超过 ¥${HIGH_COST_APPROVAL_THRESHOLD_CNY}，确认前请核对时长与分辨率`,
                `單次生成預估超過 ¥${HIGH_COST_APPROVAL_THRESHOLD_CNY}，請核對時長與解析度`,
                `Estimate exceeds ¥${HIGH_COST_APPROVAL_THRESHOLD_CNY}. Check duration and resolution.`)}
              className="inline-flex items-center gap-1 rounded-[5px] border border-amber-500/45 bg-amber-500/15 px-1.5 py-0.5 font-mono text-[11px] font-semibold text-amber-800 dark:text-amber-300 tabular-nums"
            >
              <AlertTriangle className="h-2.5 w-2.5 shrink-0" strokeWidth={2} />
              <span>{labelFor("高消耗任务 · 预计 ¥")}{formatCostCny(effectiveEstCny)}</span>
            </span>
          ) : (
            effectiveEstCny > 0 && (
              <span
                className={`rounded-[5px] border px-1.5 py-0.5 font-mono text-[11px] tabular-nums ${
                  isChecked
                    ? 'border-line bg-control text-fg-muted'
                    : 'border-line/60 bg-control/50 text-fg-faint line-through'
                }`}
              >
                {labelFor("约 ¥")}{formatCostCny(effectiveEstCny)}
              </span>
            )
          )}
          {canOpenSettings && (
            <button
              type="button"
              title={labelFor("模型与参数设置")}
              aria-label={labelFor("模型与参数设置")}
              aria-expanded={settingsOpen}
              onClick={(e) => {
                e.stopPropagation();
                onToggleSettings(task.id);
              }}
              className={`flex h-5 w-5 items-center justify-center rounded-[5px] transition-colors cursor-pointer ${
                settingsOpen
                  ? 'bg-accent-soft text-accent'
                  : 'text-fg-faint hover:bg-control hover:text-fg'
              }`}
            >
              <Settings className="h-3 w-3" strokeWidth={1.85} />
            </button>
          )}
          {task.targetNodeId && onFocusNode && (
            <button
              type="button"
              title={labelFor("定位到该画布节点")}
              aria-label={labelFor("定位到该画布节点")}
              onClick={(e) => {
                e.stopPropagation();
                onFocusNode(task.targetNodeId!);
              }}
              className="flex h-5 w-5 items-center justify-center rounded-[5px] text-fg-faint transition-colors hover:bg-control hover:text-fg cursor-pointer"
            >
              <Crosshair className="h-3 w-3" strokeWidth={1.75} />
            </button>
          )}
        </div>
      </div>

      {(audioCompat || resolvedModality === 'video') && (
        <ApprovalContent model={effectiveModelSpec} prompt={effectivePrompt} title={task.title}
          isVideo={resolvedModality === 'video'} videoHint={videoHint} purpose={audioCompat?.effPurpose} />
      )}

      {/* Expandable Inline Item Settings Popover */}
      {settingsOpen && canOpenSettings && (
        <div
          onClick={(e) => e.stopPropagation()}
          className="mt-2 ml-6 space-y-2 rounded-[8px] border border-line-strong/80 bg-elevated p-2.5 text-[11px] shadow-lm-sm"
        >
          <div className="flex items-center justify-between gap-2">
            <span className="font-semibold text-fg">
              {resolvedModality === 'audio' ? labelFor("选择兼容音频模型") : labelFor("切换生成模型")}
            </span>
            {metaHints.length > 0 && (
              <span className="truncate font-mono text-[10px] text-fg-faint">
                {metaHints.join(' · ')}
              </span>
            )}
          </div>

          {resolvedModality === 'audio' && audioCompat ? (
            <div className="space-y-1">
              {audioCompat.compatibleOptions.map((opt) => {
                const isSelected = opt.id === effectiveModelSpec;
                const isCompatBlocked = !isSelected && !opt.compatible;
                const isUnconfiguredOnly = !isSelected && opt.compatible && !opt.configured;
                return (
                  <button
                    key={opt.id}
                    type="button"
                    disabled={isCompatBlocked}
                    aria-disabled={isUnconfiguredOnly ? true : undefined}
                    title={
                      isCompatBlocked
                        ? opt.incompatReason
                        : isUnconfiguredOnly
                          ? opt.unconfiguredReason
                          : opt.label
                    }
                    onClick={() => {
                      if (isCompatBlocked || isSelected) return;
                      if (!opt.configured) {
                        handleOpenMissingProviderSettings(
                          opt.unconfiguredReason ||
                            getMissingProviderHintForNodeModel('audio', opt.id) ||
                            labelFor("未配置对应厂商 API Key"),
                        );
                        return;
                      }
                      applyTaskModelSwitch(task, 'audio', opt.id, mergedParams, {
                        onRecordParamOverride,
                      });
                    }}
                    className={`flex w-full items-center justify-between gap-2 rounded-[6px] border px-2 py-1.5 text-left transition-colors ${
                      isSelected
                        ? 'border-accent bg-accent-soft/75 font-medium text-fg'
                        : isCompatBlocked
                          ? 'border-line/60 bg-control/50 text-fg-faint opacity-65 cursor-not-allowed'
                          : isUnconfiguredOnly
                            ? 'border-line/60 bg-control/50 text-fg-faint opacity-65 hover:border-line cursor-pointer'
                            : 'border-line bg-panel text-fg-muted hover:border-line-strong hover:text-fg cursor-pointer'
                    }`}
                  >
                    <span className="min-w-0 flex-1">
                      <span className="block truncate">{opt.label}</span>
                      {!opt.configured && opt.unconfiguredReason && (
                        <span className="block truncate text-[9.5px] text-fg-faint">
                          {opt.unconfiguredReason}
                        </span>
                      )}
                    </span>
                    <span className="flex shrink-0 items-center gap-1">
                      {!opt.configured && (
                        <span className="rounded-[4px] border border-line bg-control px-1 py-0.2 text-[9.5px] font-medium text-fg-faint">
                          {labelFor("未配置")}
                        </span>
                      )}
                      {isSelected && <Check className="h-3 w-3 text-accent" strokeWidth={2.25} />}
                    </span>
                  </button>
                );
              })}
            </div>
          ) : resolvedModality === 'image' ? (
            <div className="space-y-1">
              {IMAGE_MODELS.map((m) => {
                const isSelected = m.id === effectiveModelSpec;
                const configured =
                  !providerStatus.loaded ||
                  isNodeModelProviderConfigured('image', m.id, providerStatus);
                const missingHint = !configured
                  ? getMissingProviderHintForNodeModel('image', m.id) || labelFor("未配置对应厂商 API Key")
                  : null;
                const compatReason = isSelected
                  ? null
                  : getImageModelSwitchBlockReason(
                      m.id,
                      buildClampedCandidateImageParams(mergedParams, m.id, imageRefCount),
                      imageRefCount,
                      imageSwitchOpts,
                    );
                const blockReason = compatReason ?? missingHint;
                const isCompatBlocked = !isSelected && Boolean(compatReason);
                const isUnconfiguredOnly = !isSelected && !compatReason && !configured;
                return (
                  <button
                    key={m.id}
                    type="button"
                    disabled={isCompatBlocked}
                    aria-disabled={isUnconfiguredOnly ? true : undefined}
                    title={blockReason ?? m.label}
                    onClick={() => {
                      if (isCompatBlocked || isSelected) return;
                      if (!configured) {
                        handleOpenMissingProviderSettings(missingHint);
                        return;
                      }
                      applyTaskModelSwitch(task, 'image', m.id, mergedParams, {
                        imageRefCount,
                        onRecordParamOverride,
                      });
                    }}
                    className={`flex w-full items-center justify-between gap-2 rounded-[6px] border px-2 py-1.5 text-left transition-colors ${
                      isSelected
                        ? 'border-accent bg-accent-soft/75 font-medium text-fg'
                        : isCompatBlocked
                          ? 'border-line/60 bg-control/50 text-fg-faint opacity-60 cursor-not-allowed'
                          : isUnconfiguredOnly
                            ? 'border-line/60 bg-control/50 text-fg-faint opacity-60 hover:border-line cursor-pointer'
                            : 'border-line bg-panel text-fg-muted hover:border-line-strong hover:text-fg cursor-pointer'
                    }`}
                  >
                    <span className="min-w-0 flex-1">
                      <span className="block truncate">{m.label}</span>
                      {(compatReason ?? missingHint) && (
                        <span className="block truncate text-[9.5px] text-fg-faint">
                          {compatReason ?? missingHint}
                        </span>
                      )}
                    </span>
                    <span className="flex shrink-0 items-center gap-1">
                      {!configured && (
                        <span className="rounded-[4px] border border-line bg-control px-1 py-0.2 text-[9.5px] font-medium text-fg-faint">
                          {labelFor("未配置")}
                        </span>
                      )}
                      {isSelected && (
                        <Check className="h-3 w-3 shrink-0 text-accent" strokeWidth={2.25} />
                      )}
                    </span>
                  </button>
                );
              })}
            </div>
          ) : resolvedModality === 'video' ? (
            <div className="space-y-1">
              {VIDEO_MODELS.map((m) => {
                const isSelected = m.id === effectiveModelSpec;
                const configured =
                  !providerStatus.loaded ||
                  isNodeModelProviderConfigured('video', m.id, providerStatus);
                const missingHint = !configured
                  ? getMissingProviderHintForNodeModel('video', m.id) || labelFor("未配置对应厂商 API Key")
                  : null;
                const compatReason = isSelected
                  ? null
                  : getVideoModelSwitchBlockReason(
                      m.id,
                      videoRefCounts,
                      mergedParams,
                      videoSwitchOpts,
                    );
                const blockReason = compatReason ?? missingHint;
                const isCompatBlocked = !isSelected && Boolean(compatReason);
                const isUnconfiguredOnly = !isSelected && !compatReason && !configured;
                return (
                  <button
                    key={m.id}
                    type="button"
                    disabled={isCompatBlocked}
                    aria-disabled={isUnconfiguredOnly ? true : undefined}
                    title={blockReason ?? m.label}
                    onClick={() => {
                      if (isCompatBlocked || isSelected) return;
                      if (!configured) {
                        handleOpenMissingProviderSettings(missingHint);
                        return;
                      }
                      applyTaskModelSwitch(task, 'video', m.id, mergedParams, {
                        onRecordParamOverride,
                      });
                    }}
                    className={`flex w-full items-center justify-between gap-2 rounded-[6px] border px-2 py-1.5 text-left transition-colors ${
                      isSelected
                        ? 'border-accent bg-accent-soft/75 font-medium text-fg'
                        : isCompatBlocked
                          ? 'border-line/60 bg-control/50 text-fg-faint opacity-60 cursor-not-allowed'
                          : isUnconfiguredOnly
                            ? 'border-line/60 bg-control/50 text-fg-faint opacity-60 hover:border-line cursor-pointer'
                            : 'border-line bg-panel text-fg-muted hover:border-line-strong hover:text-fg cursor-pointer'
                    }`}
                  >
                    <span className="min-w-0 flex-1">
                      <span className="block truncate">{m.label}</span>
                      {(compatReason ?? missingHint) && (
                        <span className="block truncate text-[9.5px] text-fg-faint">
                          {compatReason ?? missingHint}
                        </span>
                      )}
                    </span>
                    <span className="flex shrink-0 items-center gap-1">
                      {!configured && (
                        <span className="rounded-[4px] border border-line bg-control px-1 py-0.2 text-[9.5px] font-medium text-fg-faint">
                          {labelFor("未配置")}
                        </span>
                      )}
                      {isSelected && (
                        <Check className="h-3 w-3 shrink-0 text-accent" strokeWidth={2.25} />
                      )}
                    </span>
                  </button>
                );
              })}
            </div>
          ) : resolvedModality === 'text' ? (
            <div className="space-y-1">
              {TEXT_MODELS.map((m) => {
                const isSelected = m.id === effectiveModelSpec;
                const configured =
                  !providerStatus.loaded ||
                  isNodeModelProviderConfigured('text', m.id, providerStatus);
                const missingHint = !configured
                  ? getMissingProviderHintForNodeModel('text', m.id) || labelFor("未配置对应厂商 API Key")
                  : null;
                const compatReason = isSelected
                  ? null
                  : getTextModelSwitchBlockReason(m.id, textMediaRefs, providerStatus);
                const blockReason = compatReason ?? missingHint;
                const isCompatBlocked = !isSelected && Boolean(compatReason);
                const isUnconfiguredOnly = !isSelected && !compatReason && !configured;
                return (
                  <button
                    key={m.id}
                    type="button"
                    disabled={isCompatBlocked}
                    aria-disabled={isUnconfiguredOnly ? true : undefined}
                    title={blockReason ?? m.label}
                    onClick={() => {
                      if (isCompatBlocked || isSelected) return;
                      if (!configured) {
                        handleOpenMissingProviderSettings(missingHint);
                        return;
                      }
                      applyTaskModelSwitch(task, 'text', m.id, mergedParams);
                    }}
                    className={`flex w-full items-center justify-between gap-2 rounded-[6px] border px-2 py-1.5 text-left transition-colors ${
                      isSelected
                        ? 'border-accent bg-accent-soft/75 font-medium text-fg'
                        : isCompatBlocked
                          ? 'border-line/60 bg-control/50 text-fg-faint opacity-60 cursor-not-allowed'
                          : isUnconfiguredOnly
                            ? 'border-line/60 bg-control/50 text-fg-faint opacity-60 hover:border-line cursor-pointer'
                            : 'border-line bg-panel text-fg-muted hover:border-line-strong hover:text-fg cursor-pointer'
                    }`}
                  >
                    <span className="min-w-0 flex-1">
                      <span className="block truncate">{m.label}</span>
                      {(compatReason ?? missingHint) && (
                        <span className="block truncate text-[9.5px] text-fg-faint">
                          {compatReason ?? missingHint}
                        </span>
                      )}
                    </span>
                    <span className="flex shrink-0 items-center gap-1">
                      {!configured && (
                        <span className="rounded-[4px] border border-line bg-control px-1 py-0.2 text-[9.5px] font-medium text-fg-faint">
                          {labelFor("未配置")}
                        </span>
                      )}
                      {isSelected && (
                        <Check className="h-3 w-3 shrink-0 text-accent" strokeWidth={2.25} />
                      )}
                    </span>
                  </button>
                );
              })}
            </div>
          ) : null}

          {isSeed15WithVideoRef && (
            <label className="flex items-center justify-between gap-2 rounded-[6px] border border-line bg-panel px-2 py-1.5 cursor-pointer">
              <span className="min-w-0">
                <span className="block font-medium text-fg">{labelFor("同时输出配音视频")}</span>
                <span className="block text-[10px] text-fg-faint">
                  {labelFor("关闭则仅生成纯音频节点，不派生配音视频")}
                </span>
              </span>
              <input
                type="checkbox"
                checked={includeVideoEnabled}
                  onChange={(e) => {
                    const nextVal = e.target.checked;
                    const patch = { include_video: nextVal };
                    if (onPatchTaskParams) {
                      onPatchTaskParams(task, 'audio', effectiveModelSpec, mergedParams, patch);
                    } else {
                      applyTaskParamPatch(task, 'audio', effectiveModelSpec, mergedParams, patch);
                    }
                  }}
                className="h-3.5 w-3.5 shrink-0 accent-accent cursor-pointer"
              />
            </label>
          )}
        </div>
      )}
    </div>
  );
});

let nextApprovalParamsObjId = 1;
const approvalParamsObjIdMap = new WeakMap<object, number>();
function getApprovalParamsObjId(params: Record<string, unknown> | undefined): number {
  if (!params) return 0;
  let id = approvalParamsObjIdMap.get(params);
  if (id === undefined) {
    id = nextApprovalParamsObjId++;
    approvalParamsObjIdMap.set(params, id);
  }
  return id;
}

let cachedApprovalNodesMetaVer = -1;
let cachedApprovalNodesLen = -1;
let cachedApprovalNodesSig = '';

function selectApprovalNodesSignature(state: ReturnType<typeof useCanvasStore.getState>): string {
  if (
    cachedApprovalNodesMetaVer === state.graphMetaVersion &&
    cachedApprovalNodesLen === state.nodes.length
  ) {
    return cachedApprovalNodesSig;
  }
  let sig = '';
  for (const n of state.nodes) {
    if (n.type !== 'mediaNode' || n.hidden) continue;
    const d = n.data;
    const mime = d.modality === 'image' ? String(d.output?.mime_type ?? '') : '';
    const url = d.modality === 'image' ? d.output?.url || d.output?.thumbnail_url || '' : '';
    const duration = d.modality === 'video' || d.modality === 'audio' ? d.output?.duration ?? '' : '';
    sig += `${n.id}|${d.modality}|${d.locked ? 1 : 0}|${d.model ?? ''}|${d.prompt ?? ''}|${mime}|${url}|${duration}|${getApprovalParamsObjId(d.params)};`;
  }
  cachedApprovalNodesMetaVer = state.graphMetaVersion;
  cachedApprovalNodesLen = state.nodes.length;
  cachedApprovalNodesSig = sig;
  return sig;
}

interface ApprovalTaskPricingInfo {
  videoHint?: string;
  modality: NodeModality;
  modelSpec: string;
  mergedParams: Record<string, unknown>;
  estimatedCny: number;
  imageSwitchOpts?: { prompt?: string; sourceMimeType?: string };
  videoSwitchOpts?: VideoModelSwitchOptions;
  effectivePrompt: string;
  hasKnownEmptyPrompt: boolean;
}

function approvalSpecs(params: Record<string, unknown>) {
  return [params.resolution ?? params.size, params.duration ? String(params.duration) + 's' : '',
    params.ratio ?? params.aspect_ratio].filter(Boolean).join(' · ');
}

function useWaitingApprovalBatchState(options: {
  runId: string;
  tasks?: TaskBoardItem[];
  readOnly: boolean;
  isBusy: boolean;
  suppressPlanNoteWhenStreamed: boolean;
}) {
  const { runId, tasks, readOnly, isBusy, suppressPlanNoteWhenStreamed } = options;
  const storeTasks = useRuntimeStore((s) => s.taskBoard);
  const planNote = useRuntimeStore((s) => {
    for (const info of Object.values(s.activeRunsByThread)) {
      if (info.runId === runId && info.approvalPlanNote) {
        return info.approvalPlanNote;
      }
    }
    return '';
  });
  const hasLiveStreamText = useChatStreamStore((s) => {
    if (!suppressPlanNoteWhenStreamed) return false;
    for (const st of Object.values(s.streamingByThread)) {
      if (st?.runId === runId && st.text.trim().length > 0) {
        return true;
      }
    }
    return false;
  });
  const visiblePlanNote = !(suppressPlanNoteWhenStreamed && hasLiveStreamText)
    ? planNote.trim()
    : '';
  const approvalNodesSig = useCanvasStore(selectApprovalNodesSignature);
  const canvasNodes = useMemo(() => {
    void approvalNodesSig;
    return useCanvasStore.getState().nodes;
  }, [approvalNodesSig]);
  const canvasEdges = useCanvasStore((s) => s.edges);
  const folderCharacterCards = useCanvasStore((s) => s.folderCharacterCards);
  const canvasCharacterCards = useCanvasStore((s) => s.canvasCharacterCards);
  const activeCharacterCards = useMemo(
    () => mergeActiveCharacterCards(folderCharacterCards, canvasCharacterCards),
    [folderCharacterCards, canvasCharacterCards],
  );

  const {
    videoInputTargetIds,
    imageInputTargetIds,
    audioInputCountByTargetId,
    upstreamRefCountsByTargetId,
    upstreamImageMimeByTargetId,
    videoQuoteByTargetId,
  } = useMemo(() => approvalReferences(canvasNodes, canvasEdges), [canvasEdges, canvasNodes]);

  const nodeInfoById = useMemo(() => {
    const map = new Map<
      string,
      {
        modality: NodeModality;
        locked: boolean;
        model?: string;
        prompt?: string;
        params?: Record<string, unknown>;
      }
    >();
    for (const n of canvasNodes) {
      if (n.type === 'mediaNode' && !n.hidden) {
        map.set(n.id, {
          modality: n.data.modality,
          locked: Boolean(n.data.locked),
          model: n.data.model,
          prompt: n.data.prompt,
          params: n.data.params,
        });
      }
    }
    return map;
  }, [canvasNodes]);

  const sourceTasks = tasks && tasks.length > 0 ? tasks : storeTasks;

  const pendingTasks = useMemo(() => {
    const runTasks = sourceTasks.filter(
      (t) => !t.supersededUnapproved && (!t.runId || t.runId === runId),
    );
    const explicitAwaiting = runTasks.filter(
      (t) =>
        t.awaitingApproval &&
        t.status !== 'completed' &&
        t.status !== 'cancelled' &&
        t.status !== 'failed',
    );
    if (explicitAwaiting.length > 0) return explicitAwaiting;
    return runTasks.filter((t) => t.status === 'pending');
  }, [runId, sourceTasks]);

  const [taskParamOverrides, setTaskParamOverrides] = useState<
    Record<string, Record<string, unknown>>
  >(() => ({}));

  useEffect(() => {
    setTaskParamOverrides({});
  }, [runId]);

  const recordTaskParamOverride = (
    taskId: string,
    updates: Record<string, unknown>,
    deletions?: string[],
  ) => {
    setTaskParamOverrides((prev) => {
      const existing = prev[taskId] ? { ...prev[taskId] } : {};
      Object.assign(existing, updates);
      if (deletions) {
        for (const dk of deletions) {
          delete existing[dk];
        }
      }
      if (Object.keys(existing).length === 0) {
        if (!(taskId in prev)) return prev;
        const next = { ...prev };
        delete next[taskId];
        return next;
      }
      return { ...prev, [taskId]: existing };
    });
  };

  const patchApprovalTaskParams = (
    task: TaskBoardItem,
    modality: 'image' | 'video' | 'audio',
    modelSpec: string,
    mergedParams: Record<string, unknown>,
    patch: Record<string, unknown>,
  ) => {
    recordTaskParamOverride(task.id, patch);
    applyTaskParamPatch(task, modality, modelSpec, mergedParams, patch);
  };

  const providerStatus = useHydrateApprovalProviderStatus(pendingTasks.length > 0);

  const taskPricingById = useMemo(() => {
    const map = new Map<string, ApprovalTaskPricingInfo>();
    for (const task of pendingTasks) {
      const nodeInfo = task.targetNodeId ? nodeInfoById.get(task.targetNodeId) : undefined;
      const rawMod = task.modality ?? nodeInfo?.modality;
      const modality: NodeModality =
        rawMod === 'text' || rawMod === 'image' || rawMod === 'video' || rawMod === 'audio'
          ? rawMod
          : 'image';
      const rawModel = nodeInfo?.model ?? task.modelSpec;
      const modelSpec = resolveCanonicalNodeModel(modality, rawModel);
      const taskOverride = taskParamOverrides[task.id];
      const mergedParams = {
        ...(task.params ?? {}),
        ...(nodeInfo?.params ?? {}),
        ...(taskOverride ?? {}),
      };
      const taskExtra = task as TaskBoardItem & { instruction?: string; prompt?: string };
      const effectivePrompt = modality === 'audio'
        ? approvalPrompt(taskExtra, mergedParams, nodeInfo?.prompt, modelSpec)
        : String(nodeInfo?.prompt || taskExtra.prompt || taskExtra.instruction || mergedParams.prompt || '').trim();
      const priceVoice = modality === 'audio' && isMiniMaxSpeechModel(modelSpec) && Boolean(effectivePrompt);
      // Removing the final source can change both the duration and the rate.
      // The original estimate still includes that source, even with no quote left.
      const priceVideo = modality === 'video' && Boolean(nodeInfo);
      const videoQuote = modality === 'video' && task.targetNodeId
        ? videoQuoteByTargetId.get(task.targetNodeId) : undefined;
      const pricingParams = modality === 'audio' && effectivePrompt
        ? { ...mergedParams, prompt: effectivePrompt, text: effectivePrompt }
        : videoQuote ? { ...mergedParams, ...videoQuote } : mergedParams;
      const modelChanged = Boolean(
        nodeInfo?.model &&
          resolveCanonicalNodeModel(modality, nodeInfo.model) !==
            resolveCanonicalNodeModel(modality, task.modelSpec),
      );
      const hasExplicitOverride = Boolean(taskOverride && Object.keys(taskOverride).length > 0);
      const paramsChanged =
        hasExplicitOverride ||
        (Boolean(nodeInfo?.params) && haveParamsDiverged(mergedParams, task.params));
      const estimatedCny =
        (modality === 'image' || modality === 'video' || modality === 'audio') &&
        (priceVoice || priceVideo || videoQuote || modelChanged || paramsChanged || typeof task.estimatedCny !== 'number')
          ? estimateGenerationCostCny(modality, modelSpec, pricingParams)
          : typeof task.estimatedCny === 'number'
            ? task.estimatedCny
            : estimateGenerationCostCny(modality, modelSpec, pricingParams);

      const hasKnownEmptyPrompt = Boolean(nodeInfo !== undefined && !effectivePrompt);
      const videoSwitchOpts: VideoModelSwitchOptions | undefined =
        modality === 'video'
          ? {
              prompt: effectivePrompt,
              currentModel: modelSpec,
              hasKnownEmptyPrompt,
            }
          : undefined;

      let imageSwitchOpts: { prompt?: string; sourceMimeType?: string } | undefined;
      if (modality === 'image') {
        const promptText = String(
          taskExtra.instruction ||
            taskExtra.prompt ||
            nodeInfo?.prompt ||
            mergedParams.prompt ||
            '',
        ).trim();
        const paramUrlSet = new Set<string>();
        collectParamMediaUrls(mergedParams.reference_images, paramUrlSet);
        collectParamMediaUrls(mergedParams.reference_image_url, paramUrlSet);
        collectParamMediaUrls(mergedParams.image_url, paramUrlSet);
        const firstParamUrl = paramUrlSet.size === 1 ? Array.from(paramUrlSet)[0] : undefined;
        const sourceMimeType =
          String(mergedParams.source_mime_type ?? mergedParams.mime_type ?? '').trim() ||
          (task.targetNodeId ? upstreamImageMimeByTargetId.get(task.targetNodeId) : undefined) ||
          inferImageMimeFromUrl(firstParamUrl) ||
          undefined;
        imageSwitchOpts = {
          ...(promptText ? { prompt: promptText } : {}),
          ...(sourceMimeType ? { sourceMimeType } : {}),
        };
      }

      map.set(task.id, {
        modality,
        modelSpec,
        mergedParams,
        estimatedCny,
        videoHint: modality === 'video' ? videoEstimateHint(modelSpec, pricingParams) : undefined,
        imageSwitchOpts,
        videoSwitchOpts,
        effectivePrompt,
        hasKnownEmptyPrompt,
      });
    }
    return map;
  }, [nodeInfoById, pendingTasks, taskParamOverrides, upstreamImageMimeByTargetId, videoQuoteByTargetId]);

  const { uncheckedIds, setUncheckedIds, needsReview } = useApprovalSelection(
    runId, pendingTasks, taskPricingById, nodeInfoById,
  );
  const { lockedTaskIds, directSkipIds, cascadedSkipIds, approvedTasks, skippedTasks } =
    useMemo(() => {
      const locked = new Set<string>();
      const direct = new Set<string>();
      for (const t of pendingTasks) {
        const isLocked = Boolean(
          t.targetNodeId && nodeInfoById.get(t.targetNodeId)?.locked,
        );
        if (isLocked) {
          locked.add(t.id);
          direct.add(t.id);
        } else if (uncheckedIds.has(t.id)) {
          direct.add(t.id);
        }
      }

      const cascaded = new Set<string>();
      let changed = true;
      while (changed) {
        changed = false;
        for (const t of pendingTasks) {
          if (direct.has(t.id) || cascaded.has(t.id)) continue;
          const deps = t.dependsOn ?? [];
          if (deps.some((depId) => direct.has(depId) || cascaded.has(depId))) {
            cascaded.add(t.id);
            changed = true;
          }
        }
      }

      const approved = pendingTasks.filter(
        (t) => !direct.has(t.id) && !cascaded.has(t.id),
      );
      const skipped = pendingTasks.filter(
        (t) => direct.has(t.id) || cascaded.has(t.id),
      );
      return {
        lockedTaskIds: locked,
        directSkipIds: direct,
        cascadedSkipIds: cascaded,
        approvedTasks: approved,
        skippedTasks: skipped,
      };
    }, [nodeInfoById, pendingTasks, uncheckedIds]);

  const unlockedSelectableTasks = pendingTasks.filter((t) => !lockedTaskIds.has(t.id));
  const allSelectableChecked =
    unlockedSelectableTasks.length > 0 &&
    unlockedSelectableTasks.every((t) => !uncheckedIds.has(t.id));

  const selectedCount = approvedTasks.length;
  const invalidScript = approvedTasks.some((task) => {
    const info = taskPricingById.get(task.id);
    if (info?.modality !== 'audio') return false;
    return spokenScriptTooLong(info.modelSpec, info.effectivePrompt, info.mergedParams) ||
      (info.hasKnownEmptyPrompt && isSpokenAudioRequest(info.modelSpec, info.mergedParams));
  });
  const selectedTotalCny = approvedTasks.reduce(
    (sum, t) => sum + (taskPricingById.get(t.id)?.estimatedCny ?? t.estimatedCny ?? 0),
    0,
  );
  const skippedEstimate = skippedTasks.reduce(
    (sum, t) => sum + (taskPricingById.get(t.id)?.estimatedCny ?? t.estimatedCny ?? 0), 0,
  );
  const hasAnyPendingPrice = pendingTasks.some(
    (t) => (taskPricingById.get(t.id)?.estimatedCny ?? t.estimatedCny ?? 0) > 0,
  );
  const hasApprovedPrice = approvedTasks.some(
    (t) => (taskPricingById.get(t.id)?.estimatedCny ?? t.estimatedCny ?? 0) > 0,
  );

  const highCostApprovedCount = approvedTasks.filter(
    (t) =>
      (taskPricingById.get(t.id)?.estimatedCny ?? t.estimatedCny ?? 0) >
      HIGH_COST_APPROVAL_THRESHOLD_CNY,
  ).length;
  const isBatchHighCost =
    selectedCount > 0 &&
    (selectedTotalCny > HIGH_COST_APPROVAL_THRESHOLD_CNY || highCostApprovedCount > 0);

  const switchableApprovedTasks = approvedTasks.filter((t) => {
    const mod = taskPricingById.get(t.id)?.modality;
    return mod === 'image' || mod === 'video';
  });

  const getTierSwitchBlockReasonForTask = (
    task: TaskBoardItem,
    toTier: 'economy' | 'quality',
  ): string | null => {
    const info = taskPricingById.get(task.id);
    if (!info || (info.modality !== 'video' && info.modality !== 'image')) return null;
    const targetModel = resolveTierTargetModel(info.modality, info.modelSpec, toTier);
    if (targetModel === info.modelSpec) return null;
    if (
      providerStatus.loaded &&
      !isNodeModelProviderConfigured(info.modality, targetModel, providerStatus)
    ) {
      return (
        getMissingProviderHintForNodeModel(info.modality, targetModel) || labelFor("未配置目标厂商 API Key")
      );
    }
    if (info.modality === 'image') {
      const refImgCount = resolveImageTaskRefCount(
        task.targetNodeId,
        info.mergedParams,
        upstreamRefCountsByTargetId,
      );
      return getImageModelSwitchBlockReason(
        targetModel,
        buildClampedCandidateImageParams(info.mergedParams, targetModel, refImgCount),
        refImgCount,
        info.imageSwitchOpts,
      );
    }
    const refCounts = resolveVideoTaskRefCounts(
      task.targetNodeId,
      info.mergedParams,
      upstreamRefCountsByTargetId,
      {
        prompt: info.effectivePrompt,
        activeCharacterCards,
      },
    );
    return getVideoModelSwitchBlockReason(
      targetModel,
      refCounts,
      info.mergedParams,
      info.videoSwitchOpts,
    );
  };

  const economyBlockedReasons: string[] = [];
  const qualityBlockedReasons: string[] = [];
  let eligibleForEconomyCount = 0;
  let eligibleForQualityCount = 0;
  for (const t of switchableApprovedTasks) {
    const info = taskPricingById.get(t.id);
    if (!info || (info.modality !== 'image' && info.modality !== 'video')) continue;
    const econModel = resolveTierTargetModel(info.modality, info.modelSpec, 'economy');
    if (econModel !== info.modelSpec) {
      const reason = getTierSwitchBlockReasonForTask(t, 'economy');
      if (reason) {
        if (!economyBlockedReasons.includes(reason)) economyBlockedReasons.push(reason);
      } else {
        eligibleForEconomyCount += 1;
      }
    }
    const qualModel = resolveTierTargetModel(info.modality, info.modelSpec, 'quality');
    if (qualModel !== info.modelSpec) {
      const reason = getTierSwitchBlockReasonForTask(t, 'quality');
      if (reason) {
        if (!qualityBlockedReasons.includes(reason)) qualityBlockedReasons.push(reason);
      } else {
        eligibleForQualityCount += 1;
      }
    }
  }

  const anyApprovedNotFlash = eligibleForEconomyCount > 0;
  const allEconomyDowngradesBlocked =
    !anyApprovedNotFlash && eligibleForQualityCount === 0 && economyBlockedReasons.length > 0;
  const allQualityUpgradesBlocked =
    !anyApprovedNotFlash &&
    eligibleForQualityCount === 0 &&
    !allEconomyDowngradesBlocked &&
    qualityBlockedReasons.length > 0;
  const allBatchTierSwitchesBlocked =
    allEconomyDowngradesBlocked || allQualityUpgradesBlocked;
  const tier = anyApprovedNotFlash ? 'economy' : 'quality';
  const switches = switchableApprovedTasks.flatMap((task) => {
    const info = taskPricingById.get(task.id);
    if (!info || (info.modality !== 'image' && info.modality !== 'video') ||
        getTierSwitchBlockReasonForTask(task, tier)) return [];
    const target = resolveTierTargetModel(info.modality, info.modelSpec, tier);
    if (target === info.modelSpec || (tier === 'economy' && isFlashNodeModel(info.modality, info.modelSpec))) return [];
    const imageRefCount = info.modality === 'image'
      ? resolveImageTaskRefCount(task.targetNodeId, info.mergedParams, upstreamRefCountsByTargetId) : 0;
    const after = applyTaskModelSwitch(task, info.modality, target, info.mergedParams, { imageRefCount, previewOnly: true })!;
    return [{ task, info, after, imageRefCount }];
  });
  const batchTierDeltaCny = switches.reduce((sum, s) => sum + s.after.estimatedCny - s.info.estimatedCny, 0);
  const [preview, setPreview] = useState('');
  const [undoTier, setUndoTier] = useState<typeof switches>([]);
  const revision = JSON.stringify([runId, switches.map(({ task, info, after }) =>
    [task.id, task.batchId, info.modelSpec, info.estimatedCny, info.mergedParams, after])]);
  const handleBatchSwitchTier = () => setPreview(revision);
  useEffect(() => { setPreview(''); }, [revision]);
  const showPreview = preview === revision && switches.length > 0;
  const canUndo = undoTier.length > 0 && undoTier.every(({ task, after }) => {
    const now = taskPricingById.get(task.id);
    const live = pendingTasks.find((t) => t.id === task.id);
    return live?.runId === task.runId && live?.batchId === task.batchId && live?.targetNodeId === task.targetNodeId &&
      now?.modelSpec === after.model && !lockedTaskIds.has(task.id) &&
      approvalSpecs(now.mergedParams) === approvalSpecs(after.params);
  });
  const gate = (
    <>
      {needsReview.size > 0 && <div role="status" className="my-2 max-h-32 overflow-y-auto break-words text-xs text-warn">
        {labelFor("以下项目未选中，请核对后勾选")}
        {pendingTasks.filter((task) => needsReview.has(task.id)).map((task) => (
          <p key={task.id}>{task.title} · {needsReview.get(task.id)}</p>
        ))}
      </div>}
      {showPreview && !readOnly && <div className="my-2 rounded-lg border border-line bg-panel p-2 text-xs">
        <b>{labelFor("仅调整所选中的")} {switches.length} {labelFor("项 · 模型能力可能不同")}</b>
        <p>{labelFor("本批预估 ¥")}{formatCostCny(selectedTotalCny)} → ¥{formatCostCny(selectedTotalCny + batchTierDeltaCny)}。
          应用后请重新勾选变更项，未批准前不会开始生成。</p>
        <div className="max-h-40 overflow-y-auto break-words">{switches.map(({ task, info, after }) =>
          <p key={task.id} className="my-1">
            {task.title} · {info.modelSpec.split(':').pop()} {approvalSpecs(info.mergedParams)}
            {' → '}{after.model.split(':').pop()} {approvalSpecs(after.params)}
            {' · ¥'}{formatCostCny(info.estimatedCny)} → ¥{formatCostCny(after.estimatedCny)}
          </p>)}</div>
        <button type="button" disabled={isBusy} className="mr-4 font-medium text-accent" onClick={() => {
          setPreview('');
          setUndoTier(switches);
          for (const { task, info, after, imageRefCount } of switches) {
            if (info.modality === 'image' || info.modality === 'video') {
              applyTaskModelSwitch(task, info.modality, after.model, info.mergedParams,
                { imageRefCount, onRecordParamOverride: recordTaskParamOverride });
            }
          }
        }}>{labelFor("应用调整")}</button>
        <button type="button" onClick={() => setPreview('')}>{labelFor("取消")}</button>
      </div>}
      {!showPreview && canUndo && !readOnly && <button type="button" className="my-1 text-xs text-accent"
        disabled={isBusy} onClick={() => {
          for (const { task, info, imageRefCount } of undoTier) {
            if (info.modality !== 'image' && info.modality !== 'video') continue;
            const now = taskPricingById.get(task.id)!;
            applyTaskModelSwitch(task, info.modality, info.modelSpec, now.mergedParams,
              { imageRefCount, onRecordParamOverride: recordTaskParamOverride });
            const restore = Object.fromEntries(['size', 'resolution', 'duration', 'ratio', 'aspect_ratio', 'kling_mode']
              .filter((key) => key in info.mergedParams || key in now.mergedParams)
              .map((key) => [key, info.mergedParams[key]]));
            patchApprovalTaskParams(task, info.modality, info.modelSpec, now.mergedParams, restore);
          }
          setUndoTier([]);
        }}>{labelFor("撤销本次批量调整")}</button>}
    </>
  );
  const reviewedTasks = Object.fromEntries(approvedTasks.map((task) => {
    const info = taskPricingById.get(task.id)!;
    const p = info.mergedParams;
    const node = task.targetNodeId ? nodeInfoById.get(task.targetNodeId) : undefined;
    return [task.id, {
      target_node_id: task.targetNodeId ?? null, estimated_cny: info.estimatedCny,
      model_spec: info.modelSpec || undefined,
      depends_on: task.dependsOn,
      prompt: node?.prompt,
      ratio: typeof (p.ratio ?? p.aspect_ratio) === 'string' ? String(p.ratio ?? p.aspect_ratio) : undefined,
      resolution: typeof (p.resolution ?? p.size) === 'string' ? String(p.resolution ?? p.size) : undefined,
      duration: typeof p.duration === 'number' ? p.duration : undefined,
    }];
  }));

  const toggleTask = (taskId: string) => {
    if (readOnly || isBusy || lockedTaskIds.has(taskId) || cascadedSkipIds.has(taskId)) {
      return;
    }
    setUncheckedIds((prev) => {
      const next = new Set(prev);
      if (next.has(taskId)) {
        next.delete(taskId);
      } else {
        next.add(taskId);
      }
      return next;
    });
  };

  const collectApprovedTaskModels = (): Record<string, string> => {
    const taskModelsPayload: Record<string, string> = {};
    for (const t of approvedTasks) {
      const pInfo = taskPricingById.get(t.id);
      if (
        pInfo &&
        (pInfo.modality === 'image' ||
          pInfo.modality === 'video' ||
          pInfo.modality === 'audio' ||
          pInfo.modality === 'text') &&
        pInfo.modelSpec
      ) {
        taskModelsPayload[t.id] = pInfo.modelSpec;
        persistIclOverwriteConfirmIfNeeded(
          t,
          pInfo.modality,
          pInfo.modelSpec,
          pInfo.mergedParams,
          t.targetNodeId ? (audioInputCountByTargetId.get(t.targetNodeId) ?? 0) : 0,
        );
      }
    }
    return taskModelsPayload;
  };

  const collectApprovedTaskParams = (): Record<string, Record<string, unknown>> => {
    const taskParamsPayload: Record<string, Record<string, unknown>> = {};
    for (const t of approvedTasks) {
      const over = taskParamOverrides[t.id];
      if (over && Object.keys(over).length > 0) {
        taskParamsPayload[t.id] = { ...over };
      }
    }
    return taskParamsPayload;
  };

  return {
    visiblePlanNote, reviewedTasks, gate, showPreview, skippedEstimate, tierCount: switches.length,
    pendingTasks,
    approvedTasks,
    skippedTasks,
    lockedTaskIds,
    directSkipIds,
    cascadedSkipIds,
    setUncheckedIds,
    unlockedSelectableTasks,
    allSelectableChecked,
    selectedCount,
    invalidScript,
    selectedTotalCny,
    hasAnyPendingPrice,
    hasApprovedPrice,
    highCostApprovedCount,
    isBatchHighCost,
    taskPricingById,
    videoInputTargetIds,
    imageInputTargetIds,
    audioInputCountByTargetId,
    upstreamRefCountsByTargetId,
    activeCharacterCards,
    providerStatus,
    switchableApprovedTasks,
    economyBlockedReasons,
    qualityBlockedReasons,
    anyApprovedNotFlash,
    allEconomyDowngradesBlocked,
    allQualityUpgradesBlocked,
    allBatchTierSwitchesBlocked,
    batchTierDeltaCny,
    handleBatchSwitchTier,
    toggleTask,
    recordTaskParamOverride,
    patchApprovalTaskParams,
    collectApprovedTaskModels,
    collectApprovedTaskParams,
  };
}

export const InlineWaitingApprovalBanner = memo(function InlineWaitingApprovalBanner({
  runId,
  approvingRunId,
  rejectingRunId,
  onApprove,
  onReject,
  onFocusNode,
  tasks,
  readOnly = false,
  className = '',
}: {
  runId: string;
  approvingRunId: string | null;
  rejectingRunId: string | null;
  onApprove: (runId: string, opts?: SelectiveApproveOptions) => void;
  onReject: (runId: string, taskIds: string[]) => void;
  onFocusNode?: (nodeId: string) => void;
  tasks?: TaskBoardItem[];
  readOnly?: boolean;
  className?: string;
}) {
  const copy = useCopy();
  const isBusy = approvingRunId === runId || rejectingRunId === runId;
  const [openSettingsTaskId, setOpenSettingsTaskId] = useState<string | null>(null);

  useEffect(() => {
    setOpenSettingsTaskId(null);
  }, [runId]);

  const {
    visiblePlanNote, reviewedTasks, gate, showPreview, skippedEstimate, tierCount,
    pendingTasks,
    approvedTasks,
    skippedTasks,
    lockedTaskIds,
    directSkipIds,
    cascadedSkipIds,
    setUncheckedIds,
    unlockedSelectableTasks,
    allSelectableChecked,
    selectedCount,
    invalidScript,
    selectedTotalCny,
    hasAnyPendingPrice: hasAnyPrice,
    highCostApprovedCount,
    isBatchHighCost,
    taskPricingById,
    videoInputTargetIds,
    imageInputTargetIds,
    audioInputCountByTargetId,
    upstreamRefCountsByTargetId,
    activeCharacterCards,
    providerStatus,
    switchableApprovedTasks,
    economyBlockedReasons,
    qualityBlockedReasons,
    anyApprovedNotFlash,
    allEconomyDowngradesBlocked,
    allQualityUpgradesBlocked,
    allBatchTierSwitchesBlocked,
    batchTierDeltaCny,
    handleBatchSwitchTier,
    toggleTask,
    recordTaskParamOverride,
    patchApprovalTaskParams,
    collectApprovedTaskModels,
    collectApprovedTaskParams,
  } = useWaitingApprovalBatchState({
    runId,
    tasks,
    readOnly,
    isBusy,
    suppressPlanNoteWhenStreamed: true,
  });

  if (pendingTasks.length === 0) {
    return (
      <div
        data-approval-banner="true"
        className={`flex flex-wrap items-center justify-between gap-2 rounded-[8px] border border-warn/30 bg-warn/10 px-3 py-2 text-[12px] ${className}`}
      >
        <span className="font-medium text-fg">{labelFor("等待同步任务清单与报价，请稍后核对。")}</span>
        {readOnly ? (
          <span className="shrink-0 text-[12px] font-medium text-warn">
            {labelFor("等待编辑者确认…")}
          </span>
        ) : (
          <div className="flex items-center gap-1.5">
            <button
              type="button"
              disabled
              className="inline-flex h-7 shrink-0 items-center gap-1 rounded-full border border-line-strong/80 bg-panel px-3 text-[12px] font-medium text-fg shadow-lm-sm transition hover:bg-control/75 disabled:opacity-50 cursor-pointer disabled:cursor-not-allowed"
            >
              {rejectingRunId === runId && <Loader2 className="h-3 w-3 animate-spin" />}
              <span>{labelFor("等待同步清单")}</span>
            </button>

          </div>
        )}
      </div>
    );
  }

  return (
    <div
      data-approval-banner="true"
      className={`rounded-[10px] border border-warn/35 bg-warn/8 p-3 text-[12px] ${className}`}
    >
      <div className="mb-2 flex flex-wrap items-center justify-between gap-1.5">
        <div className="flex min-w-0 items-center gap-1.5">
          <Clock className="h-3.5 w-3.5 shrink-0 text-warn" strokeWidth={1.75} />
          <span className="leading-snug font-semibold text-fg">
            {labelFor("确认后生成（共")} {pendingTasks.length} {labelFor("项生成）")}
          </span>
        </div>
        {!readOnly && (
          <div className="flex flex-wrap items-center gap-1.5">
            {switchableApprovedTasks.length > 0 && (
              <button
                type="button"
                disabled={isBusy || allBatchTierSwitchesBlocked}
                onClick={() =>
                  handleBatchSwitchTier()
                }
                title={
                  allEconomyDowngradesBlocked
                    ? `无法切为 Flash：${economyBlockedReasons.join('；')}`
                    : allQualityUpgradesBlocked
                      ? `无法切为旗舰：${qualityBlockedReasons.join('；')}`
                      : anyApprovedNotFlash
                        ? economyBlockedReasons.length > 0
                          ? `将兼容任务切换为 Flash 低成本模型（部分任务将保留当前模型：${economyBlockedReasons.join('；')}）`
                          : labelFor("将所选兼容图片/视频切换为 Flash 低成本模型")
                        : qualityBlockedReasons.length > 0
                          ? `将兼容任务切换为旗舰最高画质模型（部分任务将保留当前模型：${qualityBlockedReasons.join('；')}）`
                          : labelFor("将所选兼容图片/视频切换为旗舰最高画质模型")
                }
                className={`inline-flex items-center gap-1 rounded-[6px] border px-2 py-0.5 text-[11px] font-medium transition-colors disabled:opacity-50 ${
                  allBatchTierSwitchesBlocked ? 'cursor-not-allowed' : 'cursor-pointer'
                } ${
                  anyApprovedNotFlash || allEconomyDowngradesBlocked
                    ? 'border-ok/35 bg-ok/12 text-ok hover:bg-ok/18'
                    : 'border-line-strong bg-panel text-fg-muted hover:text-fg'
                }`}
              >
                {anyApprovedNotFlash || allEconomyDowngradesBlocked ? (
                  <Zap className="h-3 w-3 shrink-0" strokeWidth={2} />
                ) : (
                  <Sparkles className="h-3 w-3 shrink-0 text-accent" strokeWidth={1.75} />
                )}
                <span>
                  {allEconomyDowngradesBlocked
                    ? labelFor("调整所选为 Flash")
                    : allQualityUpgradesBlocked
                      ? labelFor("调整所选为旗舰")
                      : anyApprovedNotFlash
                        ? `${copy(`调整所选 ${tierCount} 项为 Flash`, `將 ${tierCount} 項改為 Flash`, `Use Flash for ${tierCount}`)}${batchTierDeltaCny < -0.005 ? ` (${copy('省','省','save')} ¥${formatCostCny(Math.abs(batchTierDeltaCny))})` : ''}`
                        : `${copy(`调整所选 ${tierCount} 项为旗舰`, `將 ${tierCount} 項改為旗艦`, `Use flagship for ${tierCount}`)}${batchTierDeltaCny > 0.005 ? ` (+¥${formatCostCny(batchTierDeltaCny)})` : ''}`}
                </span>
              </button>
            )}
            {unlockedSelectableTasks.length > 1 && (
              <button
                type="button"
                disabled={isBusy}
                onClick={() => {
                  if (allSelectableChecked) {
                    setUncheckedIds(new Set(unlockedSelectableTasks.map((t) => t.id)));
                  } else {
                    setUncheckedIds(new Set());
                  }
                }}
                className="shrink-0 text-[11px] font-medium text-fg-muted hover:text-fg disabled:opacity-50 cursor-pointer"
              >
                {allSelectableChecked ? labelFor("全不选") : labelFor("全选")}
              </button>
            )}
          </div>
        )}
      </div>

      {gate}
      {visiblePlanNote && (
        <p className="mb-2 text-[12px] leading-relaxed text-fg-muted">
          {visiblePlanNote}
        </p>
      )}

      <div className="max-h-[380px] space-y-1.5 overflow-y-auto pr-0.5">
        {pendingTasks.map((task) => {
          const isLocked = lockedTaskIds.has(task.id);
          const isCascaded = cascadedSkipIds.has(task.id);
          const isSkipped = directSkipIds.has(task.id) || isCascaded;
          const isChecked = !isSkipped;
          const pricingInfo = taskPricingById.get(task.id);
          const resolvedModality: NodeModality = pricingInfo?.modality ?? 'image';
          const effectiveModelSpec = pricingInfo?.modelSpec ?? '';
          const effectiveEstCny = pricingInfo?.estimatedCny ?? task.estimatedCny ?? 0;

          return (
            <ApprovalTaskItemCard
              key={task.id}
              task={task}
              resolvedModality={resolvedModality}
              effectiveModelSpec={effectiveModelSpec}
              videoHint={pricingInfo?.videoHint}
              mergedParams={pricingInfo?.mergedParams ?? {}}
              effectiveEstCny={effectiveEstCny}
              imageSwitchOpts={pricingInfo?.imageSwitchOpts}
              videoSwitchOpts={pricingInfo?.videoSwitchOpts}
              effectivePrompt={pricingInfo?.effectivePrompt}
              hasKnownEmptyPrompt={pricingInfo?.hasKnownEmptyPrompt}
              isLocked={isLocked}
              isCascaded={isCascaded}
              isChecked={isChecked}
              readOnly={readOnly}
              isBusy={isBusy}
              hasVideoInputEdge={Boolean(
                task.targetNodeId && videoInputTargetIds.has(task.targetNodeId),
              )}
              hasImageInputEdge={Boolean(
                task.targetNodeId && imageInputTargetIds.has(task.targetNodeId),
              )}
              audioInputEdgeCount={
                task.targetNodeId ? (audioInputCountByTargetId.get(task.targetNodeId) ?? 0) : 0
              }
              upstreamRefCountsByTargetId={upstreamRefCountsByTargetId}
              activeCharacterCards={activeCharacterCards}
              providerStatus={providerStatus}
              settingsOpen={openSettingsTaskId === task.id}
              onToggleTask={toggleTask}
              onToggleSettings={(tid) =>
                setOpenSettingsTaskId((cur) => (cur === tid ? null : tid))
              }
              onFocusNode={onFocusNode ?? focusAndSelectApprovalNode}
              onRecordParamOverride={recordTaskParamOverride}
              onPatchTaskParams={patchApprovalTaskParams}
            />
          );
        })}
      </div>

      <ApprovalBudget runId={runId} selected={selectedTotalCny} skipped={skippedEstimate} />
      {isBatchHighCost && (
        <div className="mt-2 flex flex-wrap items-center justify-between gap-2 rounded-[8px] border border-amber-500/45 bg-amber-500/12 px-2.5 py-1.5 text-[11.5px] font-medium text-amber-800 dark:text-amber-300">
          <span className="inline-flex min-w-0 items-center gap-1.5">
            <AlertTriangle className="h-3.5 w-3.5 shrink-0" strokeWidth={2} />
            <span className="truncate tabular-nums">
              {highCostApprovedCount > 0
                ? `${copy(`高消耗任务提醒（含 ${highCostApprovedCount} 项单次超 ¥${HIGH_COST_APPROVAL_THRESHOLD_CNY}）`,
                    `高額任務（${highCostApprovedCount} 項超過 ¥${HIGH_COST_APPROVAL_THRESHOLD_CNY}）`,
                    `High cost (${highCostApprovedCount} over ¥${HIGH_COST_APPROVAL_THRESHOLD_CNY})`)} · ${labelFor('约 ¥')}${formatCostCny(selectedTotalCny)}`
                : `${labelFor('高消耗任务 · 预计 ¥')}${formatCostCny(selectedTotalCny)}`}
            </span>
          </span>
          <span className="shrink-0 text-[10.5px] opacity-85">{labelFor("请核对时长与分辨率后确认")}</span>
        </div>
      )}

      <div className="mt-2.5 flex flex-wrap items-center justify-between gap-2 pt-0.5">
        <span className="text-[11px] text-fg-muted tabular-nums">
          {selectedCount === 0
            ? labelFor("当前未勾选任何节点")
            : skippedTasks.length > 0
              ? copy(`已选 ${selectedCount} 项 · 跳过 ${skippedTasks.length} 项`,
                `已選 ${selectedCount} 項 · 略過 ${skippedTasks.length} 項`,
                `${selectedCount} selected · ${skippedTasks.length} skipped`)
              : `已全选 ${selectedCount} 项`}
        </span>

        {readOnly ? (
          <span className="shrink-0 text-[12px] font-medium text-warn">
            {labelFor("等待编辑者确认…")}
          </span>
        ) : (
          <div className="flex items-center gap-1.5">
              <button
                type="button"
                disabled={isBusy}
                onClick={() => onReject(runId, pendingTasks.map((t) => t.id))}
                className="inline-flex h-7 shrink-0 items-center gap-1 rounded-[8px] border border-line bg-control px-2.5 text-[12px] font-medium text-fg transition hover:border-line-strong hover:bg-hover disabled:opacity-50 cursor-pointer disabled:cursor-not-allowed"
              >
                {rejectingRunId === runId && <Loader2 className="h-3 w-3 animate-spin" />}
                <span>{labelFor("全部跳过")}</span>
              </button>
            <button
              type="button"
              disabled={isBusy || invalidScript || showPreview || !selectedCount}
              title={invalidScript ? labelFor("请修改朗读内容或取消勾选该任务") : undefined}
              onClick={() => {
                if (!selectedCount) return;
                const taskModelsPayload = collectApprovedTaskModels();
                const taskParamsPayload = collectApprovedTaskParams();
                onApprove(runId, {
                  reviewedTasks,
                  approvedTaskIds: approvedTasks.map((t) => t.id),
                  skippedTaskIds: skippedTasks.map((t) => t.id),
                  ...(Object.keys(taskModelsPayload).length > 0
                    ? { taskModels: taskModelsPayload }
                    : {}),
                  ...(Object.keys(taskParamsPayload).length > 0
                    ? { task_params: taskParamsPayload, taskParams: taskParamsPayload }
                    : {}),
                });
              }}
              className={`lm-press inline-flex h-7 shrink-0 items-center gap-1 rounded-full px-3 text-[12px] font-medium transition disabled:opacity-50 cursor-pointer disabled:cursor-not-allowed ${
                selectedCount === 0
                  ? 'border border-line-strong bg-panel text-fg shadow-lm-sm hover:bg-control/75'
                  : 'bg-cta text-cta-fg shadow-lm-cta hover:bg-cta-hover'
              }`}
            >
              {isBusy && <Loader2 className="h-3 w-3 animate-spin" />}
              <span>
                {selectedCount === 0
                  ? labelFor("请选择任务")
                  : approvingRunId === runId
                    ? labelFor("确认中...")
                    : hasAnyPrice
                      ? `${copy('批准所选','核准所選','Approve selected')} (${selectedCount} · ${labelFor('约 ¥')}${formatCostCny(selectedTotalCny)})`
                      : `${copy('批准所选','核准所選','Approve selected')} (${selectedCount})`}
              </span>
            </button>
          </div>
        )}
      </div>
    </div>
  );
});

const RETRYABLE_OR_INFLIGHT_CONFIRM_RE =
  /可重试|正在执行中|请先在「设置|只读模式|启用白名单/;
const TERMINAL_STALE_CONFIRM_RE =
  /未找到对应的确认请求|未找到对应的对话任务记录|该轮操作已撤销|该对话任务已停止|已停止或已取消|已处理/;

export function isStaleConfirmationError(
  status: number | undefined,
  errMsg: string,
): boolean {
  if (status === 403) return false;
  if (RETRYABLE_OR_INFLIGHT_CONFIRM_RE.test(errMsg)) return false;
  if (status === 404) return true;
  return TERMINAL_STALE_CONFIRM_RE.test(errMsg);
}

function getReadOnlyConfirmHint(kind: AgentConfirmKind): string {
  if (
    kind === 'mcp_tool_call' ||
    kind === 'delete_assets' ||
    kind === 'delete_templates'
  ) {
    return '当前画布为只读模式';
  }
  return labelFor("等待编辑者确认…");
}

function renderResultPreviewWithLinks(text: string): ReactNode {
  const parts = text.split(/(https?:\/\/[^\s<>")]+)/g);
  return parts.map((part, idx) => {
    if (/^https?:\/\//i.test(part)) {
      const cleaned = part.replace(/[.,;!?，。；！？、)\]}]+$/, '');
      const trailing = part.slice(cleaned.length);
      return (
        <span key={idx}>
          <a
            href={cleaned}
            target="_blank"
            rel="noopener noreferrer"
            className="text-accent underline underline-offset-2 hover:opacity-85"
          >
            {cleaned}
          </a>
          {trailing}
        </span>
      );
    }
    return <span key={idx}>{part}</span>;
  });
}

export function formatConfirmResolvedToast(
  kind: AgentConfirmKind | string | undefined,
  deletedCount: number,
  approved: boolean,
): string {
  if (kind === 'mcp_tool_call') {
    return approved ? '已执行外部连接器调用' : '已取消外部连接器调用';
  }
  if (!approved) {
    return '已取消删除';
  }
  const count = Math.max(0, Math.floor(deletedCount || 0));
  if (count === 0) {
    return '已确认处理（目标已不存在）';
  }
  switch (kind) {
    case 'delete_assets':
      return `已删除 ${count} 项素材（支持撤销）`;
    case 'delete_character_cards':
      return count > 1 ? `已删除 ${count} 张角色卡（支持撤销）` : '已删除角色卡（支持撤销）';
    case 'delete_templates':
      return `已删除 ${count} 个模板（支持撤销）`;
    case 'delete_nodes':
    default:
      return `已删除 ${count} 个节点（支持撤销）`;
  }
}

function getConfirmInspectMeta(
  kind: AgentConfirmKind,
): { tab: 'assets' | 'templates' | 'characters'; label: string } | null {
  switch (kind) {
    case 'delete_assets':
      return { tab: 'assets', label: '查看素材库' };
    case 'delete_character_cards':
      return { tab: 'characters', label: '查看角色卡' };
    case 'delete_templates':
      return { tab: 'templates', label: '查看模板' };
    case 'delete_nodes':
    default:
      return null;
  }
}

function getConfirmCardMeta(conf: AgentConfirmItem) {
  switch (conf.kind) {
    case 'mcp_tool_call': {
      const label =
        conf.connectorName && conf.toolName
          ? `${conf.connectorName} · ${conf.toolName}`
          : conf.titles[0] || '外部连接器';
      const title = `确认调用外部连接器「${label}」？`;
      return {
        Icon: Plug,
        drawerTitle: title,
        floatingTitle: title,
        confirmLabel: '确认执行',
        isDanger: false,
      };
    }
    case 'delete_assets': {
      const count = conf.items?.length || conf.assetIds?.length || conf.titles.length || 1;
      const isHistory = conf.deleteScope === 'history';
      const title = isHistory
        ? `确认删除 ${count} 条生成历史？`
        : `确认删除 ${count} 项素材？`;
      return {
        Icon: Bookmark,
        drawerTitle: title,
        floatingTitle: title,
        confirmLabel: isHistory ? '删除历史' : '删除素材',
        isDanger: true,
      };
    }
    case 'delete_character_cards': {
      const count = conf.items?.length || conf.cardIds?.length || conf.titles.length || 1;
      const isProject = conf.scope === 'project' || conf.scope === 'folder';
      const title = isProject
        ? `确认删除 ${count} 张项目角色卡？`
        : `确认删除 ${count} 张角色卡？`;
      return {
        Icon: UserRound,
        drawerTitle: title,
        floatingTitle: title,
        confirmLabel: '删除角色卡',
        isDanger: true,
      };
    }
    case 'delete_templates': {
      const count = conf.items?.length || conf.templateIds?.length || conf.titles.length || 1;
      const title = `确认删除 ${count} 个工作流模板？`;
      return {
        Icon: LayoutTemplate,
        drawerTitle: title,
        floatingTitle: title,
        confirmLabel: '删除模板',
        isDanger: true,
      };
    }
    case 'delete_nodes':
    default: {
      const count = conf.items?.length || conf.nodeIds.length || conf.titles.length || 1;
      const title = `确认删除 ${count} 个有内容的节点？`;
      return {
        Icon: Trash2,
        drawerTitle: title,
        floatingTitle: title,
        confirmLabel: labelFor("确认删除"),
        isDanger: true,
      };
    }
  }
}

function McpArgumentsPreviewBlock({ conf }: { conf: AgentConfirmItem }) {
  const [open, setOpen] = useState(false);
  if (conf.kind !== 'mcp_tool_call') return null;
  if (!conf.argumentsPreview && !conf.lastError) return null;

  return (
    <div className="mt-2 space-y-1.5">
      {conf.argumentsPreview && (
        <div>
          <button
            type="button"
            onClick={() => setOpen((v) => !v)}
            className="inline-flex items-center gap-1 text-[11px] font-medium text-fg-muted hover:text-fg cursor-pointer"
          >
            {open ? <ChevronDown className="h-3 w-3" /> : <ChevronRight className="h-3 w-3" />}
            <span>{open ? labelFor("收起调用参数") : labelFor("查看调用参数 JSON")}</span>
          </button>
          {open && (
            <pre className="mt-1 max-h-36 overflow-auto rounded-[8px] border border-line bg-control/60 p-2 font-mono text-[11px] leading-relaxed whitespace-pre-wrap break-all text-fg-muted">
              {conf.argumentsPreview}
            </pre>
          )}
        </div>
      )}
      {conf.lastError && (
        <div className="flex items-start gap-1.5 rounded-[7px] border border-danger/30 bg-danger/10 px-2 py-1.5 text-[11px] text-danger">
          <AlertCircle className="mt-0.5 h-3 w-3 shrink-0" />
          <span className="break-words">{conf.lastError}</span>
        </div>
      )}
    </div>
  );
}

function resolveConfirmDisplayItems(conf: AgentConfirmItem): AgentConfirmDisplayItem[] {
  if (conf.kind === 'mcp_tool_call') {
    return [];
  }
  if (conf.items && conf.items.length > 0) {
    return conf.items;
  }
  const fallbackIds =
    conf.kind === 'delete_assets'
      ? (conf.assetIds ?? [])
      : conf.kind === 'delete_character_cards'
        ? (conf.cardIds ?? [])
        : conf.kind === 'delete_templates'
          ? (conf.templateIds ?? [])
          : conf.nodeIds;
  const normalizedScope = conf.scope === 'folder' ? 'project' : conf.scope;
  return conf.titles.map((title, idx) => ({
    id: fallbackIds[idx] ?? '',
    title,
    ...(normalizedScope ? { scope: normalizedScope } : {}),
  }));
}

function getConfirmItemBadges(
  item: AgentConfirmDisplayItem,
  conf: AgentConfirmItem,
): string[] {
  const badges: string[] = [];
  if (item.scope === 'project' || item.scope === 'folder') {
    badges.push('项目');
  } else if (item.scope === 'canvas') {
    badges.push('画布');
  } else if (item.spaceType === 'team') {
    badges.push('团队');
  } else if (item.spaceType === 'personal') {
    badges.push('个人');
  } else if (
    conf.kind === 'delete_character_cards' &&
    (conf.scope === 'project' || conf.scope === 'folder')
  ) {
    badges.push('项目');
  } else if (conf.kind === 'delete_character_cards' && conf.scope === 'canvas') {
    badges.push('画布');
  }

  if (item.folder) {
    badges.push(item.folder);
  } else if (badges.length === 0 && item.subtitle) {
    badges.push(item.subtitle);
  }
  return badges;
}

function ConfirmTargetChips({
  conf,
  onFocusNode,
  compact = false,
}: {
  conf: AgentConfirmItem;
  onFocusNode: (nodeId: string) => void;
  compact?: boolean;
}) {
  if (conf.kind === 'mcp_tool_call') {
    const badgeSizeCls = compact ? 'text-[10.5px]' : 'text-[11px]';
    return (
      <div className="mt-1.5 flex flex-wrap items-center gap-1.5">
        <span
          className={`inline-flex items-center rounded-[5px] border border-accent/25 bg-accent/10 px-1.5 py-0.5 ${badgeSizeCls} font-medium text-accent`}
        >
          {labelFor("个人连接器")}
        </span>
        <span
          className={`inline-flex items-center rounded-[5px] border border-warn/30 bg-warn/10 px-1.5 py-0.5 ${badgeSizeCls} font-medium text-warn`}
        >
          {labelFor("外部写入")}
        </span>
        {conf.connectorSlug && (
          <span
            className={`inline-flex items-center rounded-[5px] border border-line bg-control px-1.5 py-0.5 font-mono ${badgeSizeCls} text-fg-muted`}
          >
            {conf.connectorSlug}
          </span>
        )}
      </div>
    );
  }
  const displayItems = resolveConfirmDisplayItems(conf);
  if (displayItems.length === 0) return null;
  const isClickableNode = conf.kind === 'delete_nodes';
  const textSizeClass = compact ? 'text-[11px]' : 'text-[12px]';

  return (
    <div className="mt-2 flex max-h-28 flex-wrap gap-1.5 overflow-y-auto pr-0.5">
      {displayItems.map((item, idx) => {
        const badges = getConfirmItemBadges(item, conf);
        const content = (
          <>
            {item.thumbnailUrl && (
              <img
                src={item.thumbnailUrl}
                alt={item.title}
                className="h-4 w-4 shrink-0 rounded-[3px] object-cover"
              />
            )}
            <span className="max-w-[160px] truncate">{item.title}</span>
            {badges.map((badge, bIdx) => (
              <span
                key={`${conf.requestId}_b_${idx}_${bIdx}`}
                className="max-w-[84px] shrink-0 truncate rounded-[4px] bg-panel/80 px-1 py-0.2 text-[10px] font-normal text-fg-faint"
              >
                {badge}
              </span>
            ))}
          </>
        );

        if (isClickableNode && item.id) {
          return (
            <button
              key={`${conf.requestId}_it_${idx}`}
              type="button"
              onClick={() => onFocusNode(item.id)}
              className={`inline-flex max-w-full items-center gap-1.5 rounded-[6px] border border-line bg-control px-2 py-0.5 ${textSizeClass} font-medium text-fg transition-colors hover:border-line-strong hover:bg-hover cursor-pointer`}
            >
              {content}
            </button>
          );
        }

        return (
          <span
            key={`${conf.requestId}_it_${idx}`}
            className={`inline-flex max-w-full items-center gap-1.5 rounded-[6px] border border-line bg-control px-2 py-0.5 ${textSizeClass} font-medium text-fg`}
          >
            {content}
          </span>
        );
      })}
    </div>
  );
}

export const DrawerDeleteConfirmationCards = memo(function DrawerDeleteConfirmationCards({
  confirmations,
  confirmingRequestId,
  confirmingRequestIds,
  onFocusNode,
  onConfirmRequest,
  readOnly = false,
  folderCanEdit,
  onInspectLibrary,
}: {
  confirmations: AgentConfirmItem[];
  confirmingRequestId: string | null;
  confirmingRequestIds?: Record<string, boolean>;
  onFocusNode: (nodeId: string) => void;
  onConfirmRequest: (runId: string, requestId: string, approve: boolean) => void;
  readOnly?: boolean;
  folderCanEdit?: boolean;
  onInspectLibrary?: (tab: 'assets' | 'templates' | 'characters') => void;
}) {
  if (confirmations.length === 0) return null;
  const hasStoreConfirming = Boolean(
    confirmingRequestIds && Object.keys(confirmingRequestIds).some((k) => confirmingRequestIds[k]),
  );
  const isAnyConfirming = Boolean(confirmingRequestId) || hasStoreConfirming;

  return (
    <div className="space-y-2.5">
      {confirmations.map((conf) => {
        const isBusy = Boolean(
          confirmingRequestId === conf.requestId ||
            confirmingRequestIds?.[conf.requestId] ||
            conf.status === 'executing',
        );
        if (conf.status !== 'pending' && conf.status !== 'executing') {
          const showResultPreview =
            conf.kind === 'mcp_tool_call' &&
            conf.status === 'approved' &&
            Boolean(conf.resultPreview?.trim());
          return (
            <div
              key={conf.requestId}
              className="rounded-[8px] border border-line bg-panel px-3 py-2 text-[12px] text-fg-muted"
            >
              <div className="flex items-center justify-between gap-2">
                <span className="min-w-0 truncate">{conf.message}</span>
                <span
                  className={`shrink-0 rounded-[6px] border px-1.5 py-0.5 text-[11px] leading-none font-medium ${
                    conf.status === 'approved'
                      ? 'border-ok/25 bg-ok/12 text-ok'
                      : 'border-line bg-control text-fg-faint'
                  }`}
                >
                  {conf.status === 'approved'
                    ? conf.kind === 'mcp_tool_call'
                      ? labelFor("已确认执行")
                      : labelFor("已确认删除")
                    : conf.status === 'cancelled'
                      ? labelFor("已自动取消")
                      : labelFor("已取消")}
                </span>
              </div>
              {showResultPreview && conf.resultPreview && (
                <div className="mt-1.5 max-h-28 overflow-y-auto rounded-[6px] border border-line/80 bg-control/55 px-2.5 py-1.5 font-mono text-[11px] leading-relaxed whitespace-pre-wrap break-words text-fg-muted">
                  {renderResultPreviewWithLinks(conf.resultPreview)}
                </div>
              )}
            </div>
          );
        }
        const { Icon, drawerTitle, confirmLabel, isDanger } = getConfirmCardMeta(conf);
        const hasTargetChips =
          conf.kind === 'mcp_tool_call' || resolveConfirmDisplayItems(conf).length > 0;
        const inspectMeta = onInspectLibrary ? getConfirmInspectMeta(conf.kind) : null;
        const isProjectCharBlocked =
          conf.kind === 'delete_character_cards' &&
          (conf.scope === 'project' || conf.scope === 'folder') &&
          folderCanEdit === false;
        const cancelDisabled = isAnyConfirming || conf.status === 'executing';
        const approveDisabled = cancelDisabled || isProjectCharBlocked;
        const blockedTooltip = isProjectCharBlocked
          ? '当前无项目编辑权限，无法操作项目级角色卡'
          : undefined;
        return (
          <div
            key={conf.requestId}
            className={`lumen-anim-msg rounded-[12px] border bg-panel p-3.5 shadow-lm-sm ${
              isDanger ? 'border-warn/35' : 'border-accent/35'
            }`}
          >
            <div className="flex items-start gap-2.5">
              <span
                className={`mt-0.5 flex h-7 w-7 shrink-0 items-center justify-center rounded-[8px] ${
                  isDanger ? 'bg-warn/14 text-warn' : 'bg-accent/14 text-accent'
                }`}
              >
                <Icon className="h-3.5 w-3.5" strokeWidth={1.75} />
              </span>
              <div className="min-w-0 flex-1">
                <div className="text-[13px] font-semibold text-fg tabular-nums">{drawerTitle}</div>
                {!hasTargetChips && conf.message && (
                  <p className="mt-0.5 text-[12px] leading-relaxed text-fg-muted">
                    {conf.message}
                  </p>
                )}
                <ConfirmTargetChips conf={conf} onFocusNode={onFocusNode} />
                <McpArgumentsPreviewBlock conf={conf} />
                <div className="mt-3 flex flex-wrap items-center justify-between gap-2">
                  <div>
                    {inspectMeta && onInspectLibrary && (
                      <button
                        type="button"
                        onClick={() => onInspectLibrary(inspectMeta.tab)}
                        className="inline-flex h-7 items-center gap-1 rounded-[7px] px-2 text-[11px] font-medium text-fg-muted transition-colors hover:bg-control hover:text-fg cursor-pointer"
                      >
                        <span>{inspectMeta.label}</span>
                        <ArrowUpRight className="h-3 w-3 shrink-0" strokeWidth={1.75} />
                      </button>
                    )}
                  </div>
                  <div className="ml-auto flex items-center gap-2">
                    {readOnly ? (
                      <span className="text-[12px] font-medium text-warn">
                        {getReadOnlyConfirmHint(conf.kind)}
                      </span>
                    ) : (
                      <>
                        <button
                          type="button"
                          disabled={cancelDisabled}
                          onClick={() => onConfirmRequest(conf.runId, conf.requestId, false)}
                          className="h-7 rounded-[8px] border border-line bg-control px-3 text-[12px] font-medium text-fg transition hover:border-line-strong hover:bg-hover disabled:cursor-not-allowed disabled:opacity-50 cursor-pointer"
                        >
                          {labelFor("取消")}
                        </button>
                        <button
                          type="button"
                          disabled={approveDisabled}
                          title={blockedTooltip}
                          onClick={() => onConfirmRequest(conf.runId, conf.requestId, true)}
                          className={`lm-press inline-flex h-7 items-center gap-1 rounded-[8px] px-3 text-[12px] font-medium transition disabled:cursor-not-allowed disabled:opacity-50 cursor-pointer ${
                            isDanger
                              ? 'bg-danger text-white hover:opacity-92'
                              : 'bg-cta text-cta-fg shadow-lm-cta hover:bg-cta-hover'
                          }`}
                        >
                          {isBusy && <Loader2 className="h-3 w-3 animate-spin" />}
                          <span>{confirmLabel}</span>
                        </button>
                      </>
                    )}
                  </div>
                </div>
              </div>
            </div>
          </div>
        );
      })}
    </div>
  );
});

export const FloatingDeleteConfirmationCards = memo(function FloatingDeleteConfirmationCards({
  confirmations,
  confirmingRequestId,
  confirmingRequestIds,
  onFocusNode,
  onConfirmDelete,
  readOnly = false,
  folderCanEdit,
  onInspectLibrary,
}: {
  confirmations: AgentConfirmItem[];
  confirmingRequestId: string | null;
  confirmingRequestIds?: Record<string, boolean>;
  onFocusNode: (nodeId: string) => void;
  onConfirmDelete: (runId: string, requestId: string, approve: boolean) => void;
  readOnly?: boolean;
  folderCanEdit?: boolean;
  onInspectLibrary?: (tab: 'assets' | 'templates' | 'characters') => void;
}) {
  const hasStoreConfirming = Boolean(
    confirmingRequestIds && Object.keys(confirmingRequestIds).some((k) => confirmingRequestIds[k]),
  );
  const isAnyConfirming = Boolean(confirmingRequestId) || hasStoreConfirming;

  return (
    <>
      {confirmations.map((conf) => {
        const isBusy = Boolean(
          confirmingRequestId === conf.requestId ||
            confirmingRequestIds?.[conf.requestId] ||
            conf.status === 'executing',
        );
        const { Icon, floatingTitle, confirmLabel, isDanger } = getConfirmCardMeta(conf);
        const hasTargetChips =
          conf.kind === 'mcp_tool_call' || resolveConfirmDisplayItems(conf).length > 0;
        const inspectMeta = onInspectLibrary ? getConfirmInspectMeta(conf.kind) : null;
        const isProjectCharBlocked =
          conf.kind === 'delete_character_cards' &&
          (conf.scope === 'project' || conf.scope === 'folder') &&
          folderCanEdit === false;
        const cancelDisabled = isAnyConfirming || conf.status === 'executing';
        const approveDisabled = cancelDisabled || isProjectCharBlocked;
        const blockedTooltip = isProjectCharBlocked
          ? '当前无项目编辑权限，无法操作项目级角色卡'
          : undefined;
        return (
          <div
            key={conf.requestId}
            onClick={(e) => e.stopPropagation()}
            className={`lumen-anim-pill-float pointer-events-auto w-full rounded-[12px] border bg-elevated p-3.5 shadow-lm-md ${
              isDanger ? 'border-warn/35' : 'border-accent/35'
            }`}
          >
            <div className="flex flex-wrap items-start justify-between gap-3">
              <div className="flex min-w-0 flex-1 items-start gap-2.5">
                <span
                  className={`mt-0.5 flex h-7 w-7 shrink-0 items-center justify-center rounded-[8px] ${
                    isDanger ? 'bg-warn/14 text-warn' : 'bg-accent/14 text-accent'
                  }`}
                >
                  <Icon className="h-3.5 w-3.5" strokeWidth={1.75} />
                </span>
                <div className="min-w-0 flex-1">
                  <div className="text-[13px] font-semibold text-fg tabular-nums">
                    {floatingTitle}
                  </div>
                  {!hasTargetChips && conf.message && (
                    <p className="mt-0.5 text-[12px] leading-relaxed text-fg-muted">
                      {conf.message}
                    </p>
                  )}
                  <ConfirmTargetChips conf={conf} onFocusNode={onFocusNode} compact />
                  <McpArgumentsPreviewBlock conf={conf} />
                </div>
              </div>

              <div className="ml-auto flex shrink-0 items-center gap-1.5">
                {inspectMeta && onInspectLibrary && (
                  <button
                    type="button"
                    onClick={() => onInspectLibrary(inspectMeta.tab)}
                    className="inline-flex h-8 items-center gap-1 rounded-[8px] px-2 text-[11px] font-medium text-fg-muted transition-colors hover:bg-control hover:text-fg cursor-pointer"
                  >
                    <span>{inspectMeta.label}</span>
                    <ArrowUpRight className="h-3 w-3 shrink-0" strokeWidth={1.75} />
                  </button>
                )}
                {readOnly ? (
                  <span className="rounded-[8px] bg-warn/12 px-2.5 py-1.5 text-[12px] font-medium text-warn">
                    {getReadOnlyConfirmHint(conf.kind)}
                  </span>
                ) : (
                  <>
                    <button
                      type="button"
                      disabled={cancelDisabled}
                      onClick={() => onConfirmDelete(conf.runId, conf.requestId, false)}
                      className="h-8 rounded-[8px] border border-line bg-control px-2.5 text-[12px] font-medium text-fg transition hover:border-line-strong hover:bg-hover disabled:cursor-not-allowed disabled:opacity-50 cursor-pointer"
                    >
                      {labelFor("取消")}
                    </button>
                    <button
                      type="button"
                      disabled={approveDisabled}
                      title={blockedTooltip}
                      onClick={() => onConfirmDelete(conf.runId, conf.requestId, true)}
                      className={`lm-press inline-flex h-8 items-center gap-1 rounded-[8px] px-3 text-[12px] font-medium transition disabled:cursor-not-allowed disabled:opacity-50 cursor-pointer ${
                        isDanger
                          ? 'bg-danger text-white hover:opacity-92'
                          : 'bg-cta text-cta-fg shadow-lm-cta hover:bg-cta-hover'
                      }`}
                    >
                      {isBusy && <Loader2 className="h-3 w-3 animate-spin" />}
                      <span>{confirmLabel}</span>
                    </button>
                  </>
                )}
              </div>
            </div>
          </div>
        );
      })}
    </>
  );
});

export const FloatingWaitingApprovalCard = memo(function FloatingWaitingApprovalCard({
  approvalRunId,
  approvalTitles,
  minimized,
  setMinimized,
  approvingRunId,
  rejectingRunId,
  onOpenDrawer,
  onApprove,
  onReject,
  readOnly = false,
}: {
  approvalRunId: string;
  approvalTitles: string[];
  minimized: boolean;
  setMinimized: (minimized: boolean) => void;
  approvingRunId: string | null;
  rejectingRunId: string | null;
  onOpenDrawer: () => void;
  onApprove: (runId: string, opts?: SelectiveApproveOptions) => void;
  onReject: (runId: string, taskIds: string[]) => void;
  readOnly?: boolean;
}) {
  const copy = useCopy();
  const floatingIsBusy = approvingRunId === approvalRunId || rejectingRunId === approvalRunId;
  const [openSettingsTaskId, setOpenSettingsTaskId] = useState<string | null>(null);

  useEffect(() => {
    setOpenSettingsTaskId(null);
  }, [approvalRunId]);

  const {
    visiblePlanNote, reviewedTasks, gate, showPreview, skippedEstimate, tierCount,
    pendingTasks,
    approvedTasks,
    skippedTasks,
    lockedTaskIds,
    directSkipIds: floatingDirectSkipIds,
    cascadedSkipIds,
    selectedTotalCny: totalEstCny,
    hasApprovedPrice: hasPrice,
    invalidScript,
    highCostApprovedCount: floatingHighCostCount,
    isBatchHighCost: isFloatingBatchHighCost,
    taskPricingById,
    videoInputTargetIds: floatingVideoInputTargetIds,
    imageInputTargetIds: floatingImageInputTargetIds,
    audioInputCountByTargetId: floatingAudioInputCountByTargetId,
    upstreamRefCountsByTargetId: floatingUpstreamRefCountsByTargetId,
    activeCharacterCards,
    providerStatus: floatingProviderStatus,
    switchableApprovedTasks: switchableFloating,
    economyBlockedReasons: floatingEconomyBlockedReasons,
    qualityBlockedReasons: floatingQualityBlockedReasons,
    anyApprovedNotFlash: floatingAnyNotFlash,
    allEconomyDowngradesBlocked: floatingAllEconomyBlocked,
    allQualityUpgradesBlocked: floatingAllQualityBlocked,
    allBatchTierSwitchesBlocked: floatingAllBatchBlocked,
    batchTierDeltaCny: floatingDeltaCny,
    handleBatchSwitchTier: handleFloatingBatchSwitch,
    toggleTask: toggleFloatingTask,
    recordTaskParamOverride: floatingRecordTaskParamOverride,
    patchApprovalTaskParams: floatingPatchApprovalTaskParams,
    collectApprovedTaskModels,
    collectApprovedTaskParams,
  } = useWaitingApprovalBatchState({
    runId: approvalRunId,
    readOnly,
    isBusy: floatingIsBusy,
    suppressPlanNoteWhenStreamed: false,
  });

  const itemCount =
    pendingTasks.length > 0 ? approvedTasks.length : Math.max(1, approvalTitles.length);
  const noSelection = pendingTasks.length > 0 && approvedTasks.length === 0;

  if (minimized) {
    return (
      <button
        type="button"
        onClick={() => setMinimized(false)}
        className="lumen-anim-pill-float pointer-events-auto inline-flex h-8 items-center gap-2 rounded-[8px] border border-warn/35 bg-elevated px-3 text-[12px] font-medium text-warn shadow-lm-md transition-colors hover:bg-control cursor-pointer tabular-nums"
      >
        <Clock className="h-3.5 w-3.5 animate-pulse text-warn" strokeWidth={1.75} />
        <span>
          {readOnly
            ? `${labelFor('等待编辑者确认…')} (${itemCount})`
            : `${copy('待确认生成','待確認生成','Awaiting approval')} (${itemCount}${hasPrice ? ` · ${labelFor('约 ¥')}${formatCostCny(totalEstCny)}` : ''})`}
        </span>
      </button>
    );
  }

  return (
    <div
      onClick={(e) => e.stopPropagation()}
      className="lumen-anim-pill-float pointer-events-auto w-full rounded-[12px] border border-warn/35 bg-elevated p-3.5 shadow-lm-md"
    >
      <div className="flex flex-wrap items-start justify-between gap-1.5">
        <div className="flex min-w-0 flex-1 items-start gap-2">
          <HelpCircle className="mt-0.5 h-4 w-4 shrink-0 text-warn" strokeWidth={1.75} />
          <span className="leading-snug text-[13px] font-semibold text-fg tabular-nums">
            {labelFor("确认后生成（")}{itemCount} {labelFor("项生成节点已就绪")}
            {skippedTasks.length > 0 ? ` · ${skippedTasks.length} ${copy('项跳过','項略過','skipped')}` : ''}
            {hasPrice ? ` · ${labelFor('约 ¥')}${formatCostCny(totalEstCny)}` : ''}{copy('）','）',')')}
          </span>
        </div>
        <button
          type="button"
          title={labelFor("收起为提示条")}
          onClick={() => setMinimized(true)}
          className="flex h-6 w-6 shrink-0 items-center justify-center rounded-[6px] text-fg-muted hover:bg-control hover:text-fg cursor-pointer"
        >
          <X className="h-3.5 w-3.5" strokeWidth={1.75} />
        </button>
      </div>

      {gate}
      {visiblePlanNote && (
        <p className="mt-1.5 text-[12px] leading-relaxed text-fg-muted">
          {visiblePlanNote}
        </p>
      )}

      {pendingTasks.length > 0 ? (
        <div className="mt-2.5 max-h-[340px] space-y-1.5 overflow-y-auto pr-0.5">
          {pendingTasks.map((task) => {
            const isLocked = lockedTaskIds.has(task.id);
            const isCascaded = cascadedSkipIds.has(task.id);
            const isChecked = !floatingDirectSkipIds.has(task.id) && !isCascaded;
            const pricingInfo = taskPricingById.get(task.id);
            const resolvedModality: NodeModality = pricingInfo?.modality ?? 'image';
            return (
              <ApprovalTaskItemCard
                key={task.id}
                task={task}
                resolvedModality={resolvedModality}
                effectiveModelSpec={pricingInfo?.modelSpec ?? ''}
                videoHint={pricingInfo?.videoHint}
                mergedParams={pricingInfo?.mergedParams ?? {}}
                effectiveEstCny={pricingInfo?.estimatedCny ?? task.estimatedCny ?? 0}
                imageSwitchOpts={pricingInfo?.imageSwitchOpts}
                videoSwitchOpts={pricingInfo?.videoSwitchOpts}
                effectivePrompt={pricingInfo?.effectivePrompt}
                hasKnownEmptyPrompt={pricingInfo?.hasKnownEmptyPrompt}
                isLocked={isLocked}
                isCascaded={isCascaded}
                isChecked={isChecked}
                readOnly={readOnly}
                isBusy={floatingIsBusy}
                hasVideoInputEdge={Boolean(
                  task.targetNodeId &&
                    floatingVideoInputTargetIds.has(task.targetNodeId),
                )}
                hasImageInputEdge={Boolean(
                  task.targetNodeId &&
                    floatingImageInputTargetIds.has(task.targetNodeId),
                )}
                audioInputEdgeCount={
                  task.targetNodeId
                    ? (floatingAudioInputCountByTargetId.get(task.targetNodeId) ?? 0)
                    : 0
                }
                upstreamRefCountsByTargetId={floatingUpstreamRefCountsByTargetId}
                activeCharacterCards={activeCharacterCards}
                providerStatus={floatingProviderStatus}
                settingsOpen={openSettingsTaskId === task.id}
                onToggleTask={toggleFloatingTask}
                onToggleSettings={(tid) =>
                  setOpenSettingsTaskId((cur) => (cur === tid ? null : tid))
                }
                onFocusNode={focusAndSelectApprovalNode}
                onRecordParamOverride={floatingRecordTaskParamOverride}
                onPatchTaskParams={floatingPatchApprovalTaskParams}
              />
            );
          })}
        </div>
      ) : approvalTitles.length > 0 ? (
        <div className="mt-2 flex flex-wrap gap-1.5">
          {approvalTitles.slice(0, 6).map((t, idx) => (
            <span
              key={`${approvalRunId}_t_${idx}`}
              className="rounded-[6px] border border-warn/25 bg-warn/10 px-2 py-0.5 text-[12px] font-medium text-fg"
            >
              {t}
            </span>
          ))}
          {approvalTitles.length > 6 && (
            <span className="px-1 py-0.5 text-[11px] text-fg-faint tabular-nums">
              +{approvalTitles.length - 6}
            </span>
          )}
        </div>
      ) : null}

      {pendingTasks.length > 0 && <ApprovalBudget runId={approvalRunId} selected={totalEstCny} skipped={skippedEstimate} />}
      {isFloatingBatchHighCost && (
        <div className="mt-2.5 flex flex-wrap items-center justify-between gap-2 rounded-[8px] border border-amber-500/45 bg-amber-500/12 px-2.5 py-1.5 text-[11.5px] font-medium text-amber-800 dark:text-amber-300">
          <span className="inline-flex min-w-0 items-center gap-1.5">
            <AlertTriangle className="h-3.5 w-3.5 shrink-0" strokeWidth={2} />
            <span className="truncate tabular-nums">
              {floatingHighCostCount > 0
                ? `${copy(`高消耗任务提醒（含 ${floatingHighCostCount} 项单次超 ¥${HIGH_COST_APPROVAL_THRESHOLD_CNY}）`,
                    `高額任務（${floatingHighCostCount} 項超過 ¥${HIGH_COST_APPROVAL_THRESHOLD_CNY}）`,
                    `High cost (${floatingHighCostCount} over ¥${HIGH_COST_APPROVAL_THRESHOLD_CNY})`)} · ${labelFor('约 ¥')}${formatCostCny(totalEstCny)}`
                : `${labelFor('高消耗任务 · 预计 ¥')}${formatCostCny(totalEstCny)}`}
            </span>
          </span>
          <span className="shrink-0 text-[10.5px] opacity-85">{labelFor("请核对时长与分辨率后确认")}</span>
        </div>
      )}

      <div className="mt-3 flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-1.5">
          <button
            type="button"
            onClick={onOpenDrawer}
            className="inline-flex items-center gap-1 rounded-[6px] px-2 py-1 text-[12px] font-medium text-fg-muted hover:bg-control hover:text-fg cursor-pointer"
          >
            <span>{readOnly ? labelFor("查看详情") : labelFor("分节点勾选/改模")}</span>
            <ArrowUpRight className="h-3.5 w-3.5" strokeWidth={1.75} />
          </button>
          {!readOnly && switchableFloating.length > 0 && (
            <button
              type="button"
              disabled={floatingIsBusy || floatingAllBatchBlocked}
              onClick={() =>
                handleFloatingBatchSwitch()
              }
              title={
                floatingAllEconomyBlocked
                  ? `无法切为 Flash：${floatingEconomyBlockedReasons.join('；')}`
                  : floatingAllQualityBlocked
                    ? `无法切为旗舰：${floatingQualityBlockedReasons.join('；')}`
                    : floatingAnyNotFlash
                      ? floatingEconomyBlockedReasons.length > 0
                        ? `将兼容任务切换为 Flash 低成本模型（部分任务将保留当前模型：${floatingEconomyBlockedReasons.join('；')}）`
                        : labelFor("将所选兼容图片/视频切换为 Flash 低成本模型")
                      : floatingQualityBlockedReasons.length > 0
                        ? `将兼容任务切换为旗舰最高画质模型（部分任务将保留当前模型：${floatingQualityBlockedReasons.join('；')}）`
                        : labelFor("将所选兼容图片/视频切换为旗舰最高画质模型")
              }
              className={`inline-flex items-center gap-1 rounded-[6px] border px-2 py-0.5 text-[11px] font-medium transition-colors disabled:opacity-50 tabular-nums ${
                floatingAllBatchBlocked ? 'cursor-not-allowed' : 'cursor-pointer'
              } ${
                floatingAnyNotFlash || floatingAllEconomyBlocked
                  ? 'border-ok/35 bg-ok/12 text-ok hover:bg-ok/18'
                  : 'border-line bg-control text-fg-muted hover:text-fg'
              }`}
            >
              {floatingAnyNotFlash || floatingAllEconomyBlocked ? (
                <Zap className="h-3 w-3 shrink-0" strokeWidth={2} />
              ) : (
                <Sparkles className="h-3 w-3 shrink-0 text-accent" strokeWidth={1.75} />
              )}
              <span>
                {floatingAllEconomyBlocked
                  ? labelFor("调整所选为 Flash")
                  : floatingAllQualityBlocked
                    ? labelFor("调整所选为旗舰")
                    : floatingAnyNotFlash
                      ? `${copy(`调整所选 ${tierCount} 项为 Flash`, `將 ${tierCount} 項改為 Flash`, `Use Flash for ${tierCount}`)}${floatingDeltaCny < -0.005 ? ` (${copy('省','省','save')} ¥${formatCostCny(Math.abs(floatingDeltaCny))})` : ''}`
                      : `${copy(`调整所选 ${tierCount} 项为旗舰`, `將 ${tierCount} 項改為旗艦`, `Use flagship for ${tierCount}`)}${floatingDeltaCny > 0.005 ? ` (+¥${formatCostCny(floatingDeltaCny)})` : ''}`}
              </span>
            </button>
          )}
        </div>

        {readOnly ? (
          <span className="rounded-[8px] bg-warn/12 px-3 py-1.5 text-[12px] font-medium text-warn">
            {labelFor("等待编辑者确认…")}
          </span>
        ) : (
          <div className="flex items-center gap-2">
            <button
              type="button"
              disabled={floatingIsBusy || !pendingTasks.length}
              onClick={() => onReject(approvalRunId, pendingTasks.map((t) => t.id))}
              className="inline-flex h-8 items-center gap-1 rounded-[8px] border border-line bg-control px-3 text-[12px] font-medium text-fg transition hover:border-line-strong hover:bg-hover disabled:opacity-50 cursor-pointer"
            >
              {rejectingRunId === approvalRunId && <Loader2 className="h-3 w-3 animate-spin" />}
              <span>{approvedTasks.length ? labelFor("跳过生成") : labelFor("全部跳过")}</span>
            </button>
            <button
              type="button"
              disabled={floatingIsBusy || invalidScript || showPreview || !approvedTasks.length}
              title={invalidScript ? labelFor("请修改朗读内容或取消勾选该任务") : undefined}
              onClick={() => {
                const taskModelsPayload = collectApprovedTaskModels();
                const taskParamsPayload = collectApprovedTaskParams();
                const hasTaskModelsPayload = Object.keys(taskModelsPayload).length > 0;
                const hasTaskParamsPayload = Object.keys(taskParamsPayload).length > 0;
                if (!approvedTasks.length) return;
                const approveOpts: SelectiveApproveOptions = {
                  reviewedTasks,
                  approvedTaskIds: approvedTasks.map((t) => t.id),
                  skippedTaskIds: skippedTasks.map((t) => t.id),
                  ...(hasTaskModelsPayload ? { taskModels: taskModelsPayload } : {}),
                  ...(hasTaskParamsPayload ? { task_params: taskParamsPayload, taskParams: taskParamsPayload } : {}),
                };
                onApprove(approvalRunId, approveOpts);
              }}
              className="lm-press inline-flex h-8 items-center gap-1 rounded-full bg-cta px-4 text-[12px] font-medium text-cta-fg shadow-lm-cta transition hover:bg-cta-hover disabled:opacity-50 cursor-pointer tabular-nums"
            >
              {approvingRunId === approvalRunId && (
                <Loader2 className="h-3 w-3 animate-spin" />
              )}
              <span>
                {!pendingTasks.length ? labelFor("等待同步清单") : noSelection
                  ? labelFor("请选择任务")
                  : approvingRunId === approvalRunId
                    ? labelFor("启动中...")
                    : hasPrice
                      ? skippedTasks.length > 0
                        ? `${copy('批准可用','核准可用','Approve available')} (${itemCount} · ${labelFor('约 ¥')}${formatCostCny(totalEstCny)})`
                        : `${labelFor('全部生成')} (${labelFor('约 ¥')}${formatCostCny(totalEstCny)})`
                      : skippedTasks.length > 0
                        ? `${copy('批准可用','核准可用','Approve available')} (${itemCount})`
                        : labelFor("全部生成")}
              </span>
            </button>
          </div>
        )}
      </div>
    </div>
  );
});
