import {
  type DragEvent,
  type MouseEvent as ReactMouseEvent,
  type PointerEvent as ReactPointerEvent,
  memo,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from 'react';
import { createPortal } from 'react-dom';
import { NodeToolbar, Position, useStore, useStoreApi, type NodeProps } from '@xyflow/react';
import {
  Activity,
  AlertTriangle,
  ArrowUp,
  Captions,
  Check,
  ChevronDown,
  Languages,
  Loader2,
  Maximize2,
  Mic,
  Minimize2,
  Music,
  Pause,
  Play,
  RefreshCw,
  Scissors,
  SlidersHorizontal,
  Smile,
  Sparkles,
  Upload,
  UserRound,
  Volume2,
  VolumeX,
} from 'lucide-react';
import {
  executeNodeDirect,
  polishNodePromptApi,
  saveNodeToAssetsApi,
  uploadAssetFile,
} from '@/api';
import { buildUploadedNodeOutput, downloadMediaFile } from '@/api/library';
import { listVoiceClonesApi, type VoiceCloneRecord } from '@/api/voiceClones';
import { resolveActiveCanvasUploadSpace } from '@/lib/canvasUpload';
import {
  NodeRefPickOverlay,
  useNodeRefPickState,
} from '@/components/canvas/nodes/NodeRefPickOverlay';
import { NodeErrorBanner } from '@/components/canvas/nodes/shared/NodeErrorBanner';
import {
  NodeBranchMenus,
  NodeFlowHandles,
  NodeSideBranchButtons,
  NodeWireDragOverlay,
} from '@/components/canvas/nodes/shared/NodeBranchingHandles';
import { NodeHeaderBar, NodeLowDetailHeader } from '@/components/canvas/nodes/shared/NodeHeaderBar';
import { NodePinColorMenu, TopBarIconBtn } from '@/components/canvas/nodes/shared/NodePinColorMenu';
import {
  NodeCardWaitingOverlay,
  useNodeApprovalState,
} from '@/components/canvas/nodes/shared/NodeStatusBadges';
import {
  NodeComposerVoiceSendControls,
  NodeContextMenuPortal,
  NodeEmptyUploadPill,
  NodeToolbarCommonActions,
} from '@/components/canvas/nodes/shared/NodeToolbarCommonActions';
import { NodeUpstreamRefStrip } from '@/components/canvas/nodes/shared/NodeUpstreamRefStrip';
import {
  AUDIO_DUBBING_LEFT_CONTEXT_ITEMS,
  AUDIO_MUSIC_LEFT_CONTEXT_ITEMS,
  AUDIO_RIGHT_GENERATE_ITEMS,
  AUDIO_SEED15_LEFT_CONTEXT_ITEMS,
  AUDIO_SEPARATE_LEFT_CONTEXT_ITEMS,
  AUDIO_VOICE_LEFT_CONTEXT_ITEMS,
  isLowDetailSelector,
  resolveNodePinColors,
  useIsSingleSelected,
  useNodeSpeechDictation,
  useUpstreamNodeRefs,
} from '@/components/canvas/nodes/shared/nodeConstants';
import { useToolbarViewportLayout } from '@/components/canvas/nodes/shared/useClampedToolbarOffset';
import { useNodeMention } from '@/components/canvas/nodes/shared/useNodeMention';
import { AtMentionMenu } from '@/components/common/AtMentionMenu';
import { Badge, SegmentedControl, Slider, Switch } from '@/components/ui';
import {
  ALL_AUDIO_VOICE_OPTIONS,
  AUDIO_DIALOGUE_ENHANCEMENT_OPTIONS,
  AUDIO_DUBBING_LANGUAGES,
  AUDIO_FORMAT_OPTIONS,
  AUDIO_MODELS,
  AUDIO_PURPOSE_OPTIONS,
  getAudioModelCapabilities,
  getMissingProviderHintForNodeModel,
  getShortNodeModelLabel,
  getVoiceOptionsForAudioModel,
  getVoicePresetProvider,
  isCosyVoiceAudioModel,
  isMiniMaxMusicModel,
  isMiniMaxSpeechModel,
  isNodeModelProviderConfigured,
  isQwen3TtsVcModel,
  isSeedAudio15Model,
  isVoiceCloneAudioModel,
  isVolcengineIcl20Model,
  MINIMAX_SPEECH_EMOTIONS,
  resolveAudioPromptForModelSwitch,
  resolveCanonicalNodeModel,
  type AudioDialogueEnhancement,
  type AudioFormat,
  type AudioPurpose,
  type MinimaxSpeechEmotion,
} from '@/config/models';
import { useEscapeLayer } from '@/hooks/useEscapeLayer';
import { usePresence } from '@/hooks/usePresence';
import {
  isDerivedEdge,
  MAX_AUDIO_REFS_FOR_AUDIO_CLONE,
  MAX_AUDIO_REFS_FOR_VOICE_CLONE,
} from '@/lib/connectionValidator';
import { useI18n } from '@/lib/i18n';
import { LAYERS } from '@/lib/layers';
import { validateMediaUploadFile } from '@/lib/mediaTools';
import { useAudioPlaybackStore } from '@/store/useAudioPlaybackStore';
import { useAuthStore } from '@/store/useAuthStore';
import { mergeActiveCharacterCards, useCanvasStore } from '@/store/useCanvasStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import type {
  CharacterCardItem,
  LumenEdge,
  LumenMediaNode,
  NodeModality,
  PinColor,
} from '@/types/canvas';

let sharedVoiceClonesCache: { userId: string; at: number; items: VoiceCloneRecord[] } | null = null;
let sharedVoiceClonesInflight: { userId: string; promise: Promise<VoiceCloneRecord[]> } | null =
  null;

function fetchVoiceClonesShared(force = false): Promise<VoiceCloneRecord[]> {
  const { token, user } = useAuthStore.getState();
  const userId = user?.id ?? '';
  if (!token || !userId) {
    return Promise.resolve([]);
  }
  const now = Date.now();
  if (
    !force &&
    sharedVoiceClonesCache &&
    sharedVoiceClonesCache.userId === userId &&
    now - sharedVoiceClonesCache.at < 10_000
  ) {
    return Promise.resolve(sharedVoiceClonesCache.items);
  }
  if (!force && sharedVoiceClonesInflight && sharedVoiceClonesInflight.userId === userId) {
    return sharedVoiceClonesInflight.promise;
  }
  const req = listVoiceClonesApi()
    .then((list) => {
      const clean = list.filter((r) => r.status !== 'deleted');
      const latestAuth = useAuthStore.getState();
      if (latestAuth.token && (latestAuth.user?.id ?? '') === userId) {
        sharedVoiceClonesCache = { userId, at: Date.now(), items: clean };
      }
      return clean;
    })
    .finally(() => {
      if (sharedVoiceClonesInflight?.promise === req) {
        sharedVoiceClonesInflight = null;
      }
    });
  sharedVoiceClonesInflight = { userId, promise: req };
  return req;
}

export type { AudioFormat, AudioPurpose };

const EMPTY_AUDIO_INCOMING_EDGES: LumenEdge[] = [];

const AUDIO_CARD_WIDTH = 336;
const AUDIO_CARD_HEIGHT = 196;
const AUDIO_SEED15_GENERATE_INDEX_BADGES: readonly NodeModality[] = ['audio'];
const NO_INDEX_BADGES: readonly NodeModality[] = [];

function resolveAudioVoiceFromParams(params?: Record<string, unknown>): string {
  if (!params) return 'auto';
  for (const key of ['voice_id', 'voice_type', 'speaker', 'voice'] as const) {
    const raw = params[key];
    if (typeof raw === 'string' && raw.trim()) {
      return raw.trim();
    }
  }
  return 'auto';
}

const WAVEFORM_BAR_HEIGHTS: readonly number[] = [
  26, 48, 34, 72, 54, 88, 42, 78, 94, 58, 38, 82, 64, 96, 50, 74, 44, 86, 62, 40, 70, 52, 36, 28,
];

function formatAudioTime(rawSec: number): string {
  if (!Number.isFinite(rawSec) || rawSec <= 0) return '00:00';
  if (rawSec < 1) {
    const tenths = Math.max(1, Math.round(rawSec * 10));
    return tenths >= 10 ? '1.0s' : `0.${tenths}s`;
  }
  const total = Math.floor(rawSec);
  const mins = Math.floor(total / 60);
  const secs = total % 60;
  return `${String(mins).padStart(2, '0')}:${String(secs).padStart(2, '0')}`;
}

function resolveAudioFormatExt(
  audioUrl: string,
  mimeType: string | undefined,
  fallbackFormat: AudioFormat,
): string {
  const urlMatch = /\.([a-z0-9]{2,5})(?:[?#]|$)/i.exec(audioUrl);
  if (urlMatch) {
    const candidate = urlMatch[1].toLowerCase();
    if (['mp3', 'wav', 'ogg', 'opus', 'flac', 'aac', 'm4a', 'webm'].includes(candidate)) {
      return candidate;
    }
  }
  const mime = (mimeType || '').toLowerCase();
  if (mime.includes('mpeg') || mime.includes('mp3')) return 'mp3';
  if (mime.includes('wav')) return 'wav';
  if (mime.includes('ogg') || mime.includes('opus')) return 'ogg';
  if (mime.includes('flac')) return 'flac';
  if (mime.includes('mp4') || mime.includes('m4a')) return 'm4a';
  if (mime.includes('aac')) return 'aac';
  if (mime.includes('webm')) return 'webm';
  return fallbackFormat === 'ogg_opus' ? 'ogg' : fallbackFormat;
}

function isEligibleAudioDrag(dt: DataTransfer): boolean {
  if (!dt.types.includes('Files')) return false;
  const item = dt.items?.[0];
  if (!item || !item.type) return true;
  return item.type.toLowerCase().startsWith('audio/');
}

function isPurposeSupportedByAudioCaps(
  p: AudioPurpose,
  caps: ReturnType<typeof getAudioModelCapabilities>,
): boolean {
  switch (p) {
    case 'voice':
      return Boolean(caps.supportsVoice);
    case 'music':
      return Boolean(caps.supportsMusic);
    case 'sfx':
      return Boolean(caps.supportsSfx);
    case 'separate':
      return Boolean(caps.supportsSeparate);
    case 'dubbing':
      return Boolean(caps.supportsDubbing);
    default:
      return false;
  }
}

function pickDefaultPurposeForAudioCaps(
  caps: ReturnType<typeof getAudioModelCapabilities>,
  is15: boolean,
): AudioPurpose {
  if (is15 && caps.supportsVoice) return 'voice';
  if (caps.supportsVoice && !caps.supportsMusic) return 'voice';
  if (caps.supportsMusic && !caps.supportsVoice) return 'music';
  if (!is15 && caps.supportsMusic) return 'music';
  if (caps.supportsVoice) return 'voice';
  if (caps.supportsMusic) return 'music';
  if (caps.supportsSfx) return 'sfx';
  return 'voice';
}

function resolveAudioEmotionFromParams(params?: Record<string, unknown>): MinimaxSpeechEmotion {
  const raw = String(params?.emotion ?? 'auto').trim().toLowerCase();
  const matched = MINIMAX_SPEECH_EMOTIONS.find((e) => e.id === raw);
  return matched ? matched.id : 'auto';
}

function normalizeExplicitAudioPurposeToken(rawVal: unknown): AudioPurpose | null {
  if (typeof rawVal !== 'string') return null;
  const v = rawVal.trim().toLowerCase();
  if (!v) return null;
  if (v === 'music' || v === 'bgm' || v === 'instrumental') return 'music';
  if (v === 'sfx' || v === 'foley' || v === 'sound_effect' || v === 'sound_effects') return 'sfx';
  if (
    v === 'voice' ||
    v === 'vocal' ||
    v === 'vocals' ||
    v === 'speaker' ||
    v === 'tts' ||
    v === 'speech' ||
    v === 'voiceover'
  ) {
    return 'voice';
  }
  if (v === 'separate' || v === 'split' || v === 'stem' || v === 'stems') return 'separate';
  if (v === 'dubbing' || v === 'dub' || v === 'translate_dub') return 'dubbing';
  return null;
}

function inferAudioPurposeFromKeywords(title?: string | null, prompt?: string | null): AudioPurpose | null {
  const combined = `${title ?? ''} ${prompt ?? ''}`.trim();
  if (!combined) return null;
  if (/配乐|BGM|背景音乐|伴奏|纯音乐/i.test(combined)) return 'music';
  if (/音效|拟音|环境音|雨声|脚步|刺啦|SFX|Foley/i.test(combined)) return 'sfx';
  if (/配音|旁白|独白|台词|对白|人声/i.test(combined)) return 'voice';
  return null;
}

function resolveSemanticAudioPurposeHint(meta?: {
  output?: Record<string, unknown> | null;
  params?: Record<string, unknown> | null;
  title?: string | null;
  prompt?: string | null;
}): AudioPurpose | null {
  if (!meta) return null;
  const out = meta.output;
  const activeVerNum = typeof out?.active_version === 'number' ? out.active_version : undefined;
  const outVersions = Array.isArray(out?.versions) ? (out.versions as Record<string, unknown>[]) : [];
  const activeVer =
    (activeVerNum !== undefined ? outVersions.find((v) => v?.version === activeVerNum) : null) ??
    outVersions[outVersions.length - 1] ??
    null;
  const candidates: unknown[] = [
    activeVer?.purpose,
    out?.purpose,
    activeVer?.track_type,
    out?.track_type,
    meta.params?.purpose,
    meta.params?.source_purpose,
  ];
  for (const c of candidates) {
    const parsed = normalizeExplicitAudioPurposeToken(c);
    if (parsed) return parsed;
  }
  return inferAudioPurposeFromKeywords(meta.title, meta.prompt);
}

function resolveAudioPurposeFromParams(
  params?: Record<string, unknown>,
  model?: unknown,
  extraMeta?: {
    output?: Record<string, unknown> | null;
    title?: string | null;
    prompt?: string | null;
  },
): AudioPurpose {
  const canonical = resolveCanonicalNodeModel('audio', model);
  if (isVoiceCloneAudioModel(canonical)) {
    return 'voice';
  }
  const caps = getAudioModelCapabilities(canonical);
  const is15 = isSeedAudio15Model(canonical);
  const rawPurpose = String(params?.purpose ?? '').trim().toLowerCase();
  const rawTask = String(params?.audio_task_type ?? '').trim().toLowerCase();
  const isSeparateToken = (v: string) =>
    v === 'separate' || v === 'split' || v === 'stem' || v === 'stems';
  const isDubbingToken = (v: string) =>
    v === 'dubbing' || v === 'dub' || v === 'translate_dub';
  const isExplicitGenerateTask = (v: string) =>
    v === 'generate' || v === 'tts' || v === 'voice' || v === 'music' || v === 'sfx';

  if (caps.supportsSeparate || caps.supportsDubbing) {
    if (caps.supportsSeparate && isSeparateToken(rawTask)) {
      return 'separate';
    }
    if (caps.supportsDubbing && isDubbingToken(rawTask)) {
      return 'dubbing';
    }
    if (!isExplicitGenerateTask(rawTask)) {
      if (caps.supportsSeparate && isSeparateToken(rawPurpose)) {
        return 'separate';
      }
      if (caps.supportsDubbing && isDubbingToken(rawPurpose)) {
        return 'dubbing';
      }
      const rawDub = params?.dubbing_config;
      if (
        caps.supportsDubbing &&
        !rawPurpose &&
        !rawTask &&
        rawDub &&
        typeof rawDub === 'object' &&
        !Array.isArray(rawDub) &&
        Object.keys(rawDub as Record<string, unknown>).length > 0
      ) {
        return 'dubbing';
      }
    }
  }

  const semanticHint = resolveSemanticAudioPurposeHint({
    output: extraMeta?.output ?? null,
    params: params ?? null,
    title: extraMeta?.title,
    prompt: extraMeta?.prompt,
  });
  if (semanticHint && isPurposeSupportedByAudioCaps(semanticHint, caps)) {
    return semanticHint;
  }

  if (AUDIO_PURPOSE_OPTIONS.some((p) => p.id === rawPurpose)) {
    const candidate = rawPurpose as AudioPurpose;
    if (isPurposeSupportedByAudioCaps(candidate, caps)) {
      return candidate;
    }
  }
  return pickDefaultPurposeForAudioCaps(caps, is15);
}

const AUDIO_STEM_TYPE_LABELS: Record<string, string> = {
  speaker: '人声轨',
  vocal: '人声轨',
  voice: '人声轨',
  bgm: '配乐轨',
  music: '配乐轨',
  sfx: '音效轨',
  composite: '复合轨',
};

function validateCustomAudioVoiceId(
  raw: string,
  targetModel?: string,
): { valid: boolean; error?: string } {
  const trimmed = raw.trim();
  if (!trimmed) return { valid: false };
  if (/\s/.test(trimmed)) {
    return { valid: false, error: '音色 ID 不能包含空格或空白字符' };
  }
  if (targetModel && isVolcengineIcl20Model(targetModel)) {
    if (/^S_[A-Za-z0-9_-]{2,}$/.test(trimmed) || /^vcl_[A-Za-z0-9_-]{2,}$/.test(trimmed)) {
      return { valid: true };
    }
    return {
      valid: false,
      error: '火山 ICL 2.0 仅支持 S_... 槽位 ID 或 vcl_... 复刻音色 ID',
    };
  }
  if (targetModel && isCosyVoiceAudioModel(targetModel)) {
    if (
      /^cosyvoice-[A-Za-z0-9_.-]{2,}$/i.test(trimmed) ||
      /^vcl_[A-Za-z0-9_-]{2,}$/.test(trimmed)
    ) {
      return { valid: true };
    }
    return {
      valid: false,
      error: 'CosyVoice 复刻仅支持 cosyvoice-... 或 vcl_... 音色 ID',
    };
  }
  if (targetModel && isQwen3TtsVcModel(targetModel)) {
    if (
      /^qwen3?-tts-vc-[A-Za-z0-9_.-]{2,}$/i.test(trimmed) ||
      /^vcl_[A-Za-z0-9_-]{2,}$/.test(trimmed)
    ) {
      return { valid: true };
    }
    return {
      valid: false,
      error: 'Qwen3-TTS-VC 仅支持 qwen-tts-vc-... / qwen3-tts-vc-... 或 vcl_... 音色 ID',
    };
  }
  const match = /^(speaker|file):\/\/(.+)$/.exec(trimmed);
  if (!match || !match[2].trim()) {
    return {
      valid: false,
      error: '自定义音色须以 speaker:// 或 file:// 开头且包含非空 ID',
    };
  }
  return { valid: true };
}

function probeLocalAudioDuration(file: File, timeoutMs = 4000): Promise<number | undefined> {
  return new Promise((resolve) => {
    if (typeof Audio === 'undefined' || typeof URL === 'undefined' || !URL.createObjectURL) {
      resolve(undefined);
      return;
    }
    const objectUrl = URL.createObjectURL(file);
    const el = new Audio();
    el.preload = 'metadata';
    let settled = false;
    const finish = (val: number | undefined) => {
      if (settled) return;
      settled = true;
      window.clearTimeout(timer);
      el.onloadedmetadata = null;
      el.ondurationchange = null;
      el.onerror = null;
      try {
        el.removeAttribute('src');
        el.load();
      } catch {
        // ignore cleanup error
      }
      URL.revokeObjectURL(objectUrl);
      resolve(val);
    };
    const tryReadDuration = () => {
      if (Number.isFinite(el.duration) && el.duration > 0) {
        finish(Math.round(el.duration * 100) / 100);
      }
    };
    const timer = window.setTimeout(() => finish(undefined), timeoutMs);
    el.onloadedmetadata = tryReadDuration;
    el.ondurationchange = tryReadDuration;
    el.onerror = () => finish(undefined);
    el.src = objectUrl;
  });
}

const AudioPlaybackScrubber = memo(function AudioPlaybackScrubber({
  nodeId,
  audioUrl,
  metaDuration,
  isBusy,
  gracefulLanding,
  gracefulLandingMessage,
  progress,
}: {
  nodeId: string;
  audioUrl: string;
  metaDuration: number;
  isBusy: boolean;
  gracefulLanding?: boolean;
  gracefulLandingMessage?: string;
  progress: number;
}) {
  const isPlaying = useAudioPlaybackStore(
    (s) => s.activeNodeId === nodeId && s.activeUrl === audioUrl && s.isPlaying,
  );
  const currentTime = useAudioPlaybackStore((s) =>
    s.activeNodeId === nodeId && s.activeUrl === audioUrl ? s.currentTime : 0,
  );
  const storeDuration = useAudioPlaybackStore((s) =>
    s.activeNodeId === nodeId && s.activeUrl === audioUrl ? s.duration : 0,
  );
  const isMuted = useAudioPlaybackStore((s) => s.muted);
  const playbackRate = useAudioPlaybackStore((s) => s.playbackRate);

  const waveformRef = useRef<HTMLDivElement | null>(null);
  const isScrubbingRef = useRef(false);

  const effectiveDuration = storeDuration > 0 ? storeDuration : metaDuration;
  const playbackRatio =
    effectiveDuration > 0 ? Math.min(1, Math.max(0, currentTime / effectiveDuration)) : 0;

  const handleTogglePlay = (e: ReactMouseEvent<HTMLButtonElement>) => {
    e.stopPropagation();
    if (!audioUrl) return;
    useAudioPlaybackStore.getState().toggle(nodeId, audioUrl, metaDuration);
  };

  const seekWaveformAtClientX = (clientX: number) => {
    const box = waveformRef.current?.getBoundingClientRect();
    if (!box || box.width <= 0) return;
    const st = useAudioPlaybackStore.getState();
    const isSame = st.activeNodeId === nodeId && st.activeUrl === audioUrl;
    const effDur = isSame && st.duration > 0 ? st.duration : metaDuration;
    if (effDur <= 0) return;
    const r = Math.min(1, Math.max(0, (clientX - box.left) / box.width));
    const nextTime = r * effDur;
    if (!isSame) {
      st.play(nodeId, audioUrl, metaDuration);
    }
    useAudioPlaybackStore.getState().seek(nodeId, nextTime);
  };

  const handleWaveformPointerDown = (e: ReactPointerEvent<HTMLDivElement>) => {
    e.stopPropagation();
    e.preventDefault();
    waveformRef.current?.focus({ preventScroll: true });
    isScrubbingRef.current = true;
    try {
      e.currentTarget.setPointerCapture(e.pointerId);
    } catch {
      // ignore synthetic pointer events
    }
    seekWaveformAtClientX(e.clientX);
  };

  const handleWaveformPointerMove = (e: ReactPointerEvent<HTMLDivElement>) => {
    if (!isScrubbingRef.current) return;
    e.stopPropagation();
    seekWaveformAtClientX(e.clientX);
  };

  const handleWaveformPointerEnd = (e: ReactPointerEvent<HTMLDivElement>) => {
    if (!isScrubbingRef.current) return;
    isScrubbingRef.current = false;
    e.stopPropagation();
    try {
      if (e.currentTarget.hasPointerCapture(e.pointerId)) {
        e.currentTarget.releasePointerCapture(e.pointerId);
      }
    } catch {
      // ignore
    }
  };

  const handleToggleMute = (e: ReactMouseEvent<HTMLButtonElement>) => {
    e.stopPropagation();
    const st = useAudioPlaybackStore.getState();
    st.setMuted(!st.muted);
  };

  const handleCyclePlaybackRate = (e: ReactMouseEvent<HTMLButtonElement>) => {
    e.stopPropagation();
    const st = useAudioPlaybackStore.getState();
    const curRate = st.playbackRate;
    const nextRate: 1 | 1.5 | 2 = curRate === 1 ? 1.5 : curRate === 1.5 ? 2 : 1;
    st.setPlaybackRate(nextRate);
  };

  return (
    <>
      {/* Custom Play/Pause + Interactive 24-Bar Waveform */}
      <div className="nodrag flex items-center gap-3 py-1">
        <button
          type="button"
          onPointerDown={(e) => e.stopPropagation()}
          onClick={handleTogglePlay}
          title={isPlaying ? '暂停' : '播放'}
          aria-label={isPlaying ? '暂停' : '播放'}
          style={{
            backgroundColor: 'color-mix(in srgb, var(--lm-mod-audio) 16%, transparent)',
            color: 'var(--lm-mod-audio)',
          }}
          className="nodrag flex h-8 w-8 shrink-0 items-center justify-center rounded-[8px] transition-opacity hover:opacity-85 cursor-pointer"
        >
          {isPlaying ? (
            <Pause className="h-4 w-4" strokeWidth={2} />
          ) : (
            <Play className="h-4 w-4" strokeWidth={2} />
          )}
        </button>

        <div
          ref={waveformRef}
          role="slider"
          tabIndex={0}
          aria-label="音频进度条"
          aria-valuemin={0}
          aria-valuemax={Math.round(effectiveDuration || 0)}
          aria-valuenow={Math.round(currentTime)}
          onPointerDown={handleWaveformPointerDown}
          onPointerMove={handleWaveformPointerMove}
          onPointerUp={handleWaveformPointerEnd}
          onPointerCancel={handleWaveformPointerEnd}
          onClick={(e) => e.stopPropagation()}
          onKeyDown={(e) => {
            if (!audioUrl) return;
            const st = useAudioPlaybackStore.getState();
            if (e.key === ' ' || e.code === 'Space') {
              e.preventDefault();
              e.stopPropagation();
              st.toggle(nodeId, audioUrl, metaDuration);
              return;
            }
            const isSame = st.activeNodeId === nodeId && st.activeUrl === audioUrl;
            const effDur = isSame && st.duration > 0 ? st.duration : metaDuration;
            if (effDur <= 0) return;
            const baseTime = isSame ? st.currentTime : 0;
            if (e.key === 'ArrowRight') {
              e.preventDefault();
              e.stopPropagation();
              if (!isSame) st.play(nodeId, audioUrl, metaDuration);
              useAudioPlaybackStore.getState().seek(nodeId, Math.min(effDur, baseTime + 2));
            } else if (e.key === 'ArrowLeft') {
              e.preventDefault();
              e.stopPropagation();
              if (!isSame) st.play(nodeId, audioUrl, metaDuration);
              useAudioPlaybackStore.getState().seek(nodeId, Math.max(0, baseTime - 2));
            } else if (e.key === 'Home') {
              e.preventDefault();
              e.stopPropagation();
              if (!isSame) st.play(nodeId, audioUrl, metaDuration);
              useAudioPlaybackStore.getState().seek(nodeId, 0);
            } else if (e.key === 'End') {
              e.preventDefault();
              e.stopPropagation();
              if (!isSame) st.play(nodeId, audioUrl, metaDuration);
              useAudioPlaybackStore.getState().seek(nodeId, effDur);
            }
          }}
          className="nodrag nopan flex h-9 flex-1 touch-none items-center justify-between gap-[3px] px-0.5 cursor-pointer select-none"
        >
          {WAVEFORM_BAR_HEIGHTS.map((hPct, idx) => {
            const isPlayed =
              playbackRatio > 0 && idx / WAVEFORM_BAR_HEIGHTS.length <= playbackRatio;
            return (
              <span
                key={idx}
                style={{
                  height: `${hPct}%`,
                  backgroundColor: isPlayed ? 'var(--lm-mod-audio)' : 'var(--lm-fg-faint)',
                }}
                className={`w-[3px] rounded-full transition-colors duration-100 ${
                  isPlayed ? '' : 'opacity-65 dark:opacity-60'
                }`}
              />
            );
          })}
        </div>
      </div>

      {/* Bottom Metadata & Controls Row */}
      <div className="nodrag flex items-center justify-between gap-2 border-t border-line pt-2">
        <span className="tabular-nums text-[11px] text-fg-muted select-none">
          {formatAudioTime(currentTime)} / {formatAudioTime(effectiveDuration)}
        </span>

        <div className="flex items-center gap-1">
          {isBusy ? (
            gracefulLanding ? (
              <span
                title={gracefulLandingMessage}
                className="inline-flex items-center gap-1 rounded-[6px] border border-warn/35 bg-warn/12 px-1.5 py-0.5 text-[11px] font-medium text-amber-800 dark:text-warn"
              >
                <span className="h-1.5 w-1.5 shrink-0 rounded-full bg-warn animate-pulse" />
                <span>收尾落盘中（已停后续）</span>
              </span>
            ) : (
              <span className="tabular-nums text-[11px] font-medium text-accent">
                生成中 {Math.max(8, progress)}%
              </span>
            )
          ) : (
            <>
              <button
                type="button"
                onPointerDown={(e) => e.stopPropagation()}
                onClick={handleToggleMute}
                title={isMuted ? '取消静音' : '静音'}
                aria-label={isMuted ? '取消静音' : '静音'}
                className={`nodrag flex h-6 w-6 items-center justify-center rounded-[6px] transition-colors cursor-pointer ${
                  isMuted ? 'bg-control text-fg' : 'text-fg-muted hover:bg-control hover:text-fg'
                }`}
              >
                {isMuted ? (
                  <VolumeX className="h-3.5 w-3.5" strokeWidth={1.75} />
                ) : (
                  <Volume2 className="h-3.5 w-3.5" strokeWidth={1.75} />
                )}
              </button>

              <button
                type="button"
                onPointerDown={(e) => e.stopPropagation()}
                onClick={handleCyclePlaybackRate}
                title="切换倍速播放"
                className={`nodrag inline-flex h-6 min-w-[34px] items-center justify-center rounded-[6px] border px-1.5 text-[11px] font-medium tabular-nums transition-colors cursor-pointer ${
                  playbackRate !== 1
                    ? 'border-accent/35 bg-accent-soft text-accent'
                    : 'border-line bg-control text-fg-muted hover:border-line-strong hover:text-fg'
                }`}
              >
                {playbackRate}x
              </button>
            </>
          )}
        </div>
      </div>
    </>
  );
});

function AudioMediaNodeComponent({ id, data, selected, dragging }: NodeProps<LumenMediaNode>) {
  const rfStore = useStoreApi();
  const isLowDetail = useStore(isLowDetailSelector);
  const isSingleSelected = useIsSingleSelected(selected);
  const authUserId = useAuthStore((s) => (s.token && s.user?.id ? s.user.id : ''));
  const canvasInteractiveLocked = useRuntimeStore((s) => s.canvasInteractiveLocked);

  const [leftBranchOpen, setLeftBranchOpen] = useState(false);
  const [rightBranchOpen, setRightBranchOpen] = useState(false);
  const audioUrl = data.output?.url || '';
  const hasAudio = Boolean(audioUrl);
  const refPick = useNodeRefPickState(id, 'audio', hasAudio);
  const canEditActiveCanvas = useCanvasStore((s) => s.canEditActiveCanvas);

  const toolbarPresence = usePresence(
    hasAudio && isSingleSelected && !leftBranchOpen && !rightBranchOpen && !refPick.active,
    160,
  );

  const { runtime, status, progress, isWaitingApproval, isBusy, lockedByAgent } =
    useNodeApprovalState(id, hasAudio);
  const isHighlighted = useRuntimeStore((s) => s.highlightedNodeId === id);
  const isFlashing = useRuntimeStore((s) => Boolean(s.flashingNodeIds[id]));
  const setNodeRuntime = useRuntimeStore((s) => s.setNodeRuntime);
  const openFullscreenNode = useRuntimeStore((s) => s.openFullscreenNode);
  const setLocalEditingNodeId = useRuntimeStore((s) => s.setLocalEditingNodeId);
  const showToast = useRuntimeStore((s) => s.showToast);
  const setComposerBanner = useRuntimeStore((s) => s.setComposerBanner);
  const startRefPickSession = useRuntimeStore((s) => s.startRefPickSession);
  const providerStatus = useRuntimeStore((s) => s.providerStatus);
  const openSettingsModal = useRuntimeStore((s) => s.openSettingsModal);

  const updateNodeData = useCanvasStore((s) => s.updateNodeData);
  const folderCharacterCards = useCanvasStore((s) => s.folderCharacterCards);
  const canvasCharacterCards = useCanvasStore((s) => s.canvasCharacterCards);
  const activeCharacterCards = useMemo(
    () => mergeActiveCharacterCards(folderCharacterCards, canvasCharacterCards),
    [folderCharacterCards, canvasCharacterCards],
  );
  const { t } = useI18n();

  // Composer state
  const [localPrompt, setLocalPrompt] = useState(data.prompt ?? '');
  const [polishing, setPolishing] = useState(false);
  const [prePolishPrompt, setPrePolishPrompt] = useState<string | null>(null);
  const promptDirtyRef = useRef(false);
  const localPromptRef = useRef(data.prompt ?? '');
  const latestServerPromptRef = useRef(data.prompt ?? '');
  localPromptRef.current = localPrompt;
  latestServerPromptRef.current = data.prompt ?? '';

  const initialServerLyrics = typeof data.params?.lyrics === 'string' ? data.params.lyrics : '';
  const [localLyrics, setLocalLyrics] = useState(initialServerLyrics);
  const lyricsDirtyRef = useRef(false);
  const localLyricsRef = useRef(initialServerLyrics);
  const latestServerLyricsRef = useRef(initialServerLyrics);
  const latestParamsRef = useRef(data.params);
  const latestModelRef = useRef(data.model);
  localLyricsRef.current = localLyrics;
  latestServerLyricsRef.current = initialServerLyrics;
  latestParamsRef.current = data.params;
  latestModelRef.current = data.model;

  const setUserPrompt = (next: string) => {
    promptDirtyRef.current = true;
    localPromptRef.current = next;
    setLocalPrompt(next);
  };

  const setUserLyrics = (next: string) => {
    lyricsDirtyRef.current = true;
    localLyricsRef.current = next;
    setLocalLyrics(next);
  };

  useEffect(() => {
    return () => {
      if (useRuntimeStore.getState().localEditingNodeId === id) {
        useRuntimeStore.getState().setLocalEditingNodeId(null);
      }
      const patch: Record<string, unknown> = {};
      if (promptDirtyRef.current && localPromptRef.current !== latestServerPromptRef.current) {
        promptDirtyRef.current = false;
        patch.prompt = localPromptRef.current;
      }
      if (
        lyricsDirtyRef.current &&
        localLyricsRef.current !== latestServerLyricsRef.current &&
        isMiniMaxMusicModel(resolveCanonicalNodeModel('audio', latestModelRef.current))
      ) {
        lyricsDirtyRef.current = false;
        const nextParams: Record<string, unknown> = { ...(latestParamsRef.current ?? {}) };
        if (localLyricsRef.current.trim()) {
          nextParams.lyrics = localLyricsRef.current;
        } else {
          delete nextParams.lyrics;
        }
        patch.params = nextParams;
      }
      if (Object.keys(patch).length > 0) {
        void useCanvasStore.getState().updateNodeData(id, patch);
      }
    };
  }, [id]);

  const [promptExpanded, setPromptExpanded] = useState(false);
  const [selectedModel, setSelectedModel] = useState(() =>
    resolveCanonicalNodeModel('audio', data.model),
  );
  const [purpose, setPurpose] = useState<AudioPurpose>(() =>
    resolveAudioPurposeFromParams(data.params, data.model, {
      output: (data.output as Record<string, unknown> | undefined) ?? null,
      title: data.title,
      prompt: data.prompt,
    }),
  );
  const [voiceId, setVoiceId] = useState<string>(() => {
    const raw = resolveAudioVoiceFromParams(data.params);
    return isVoiceCloneAudioModel(resolveCanonicalNodeModel('audio', data.model)) && raw === 'auto'
      ? ''
      : raw;
  });
  const [audioFormat, setAudioFormat] = useState<AudioFormat>(
    (data.params?.format as AudioFormat | undefined) ?? 'wav',
  );
  const [speedRatio, setSpeedRatio] = useState<number>(Number(data.params?.speed_ratio ?? 1.0));
  const [pitch, setPitch] = useState<number>(Number(data.params?.pitch ?? 0));
  const [volumeRatio, setVolumeRatio] = useState<number>(Number(data.params?.volume_ratio ?? 1.0));
  const [subtitlesOn, setSubtitlesOn] = useState<boolean>(Boolean(data.params?.subtitles ?? false));
  const [targetLanguage, setTargetLanguage] = useState<string>(() => {
    const rawDub = data.params?.dubbing_config as Record<string, unknown> | undefined;
    const lang = String(rawDub?.target_language ?? data.params?.target_language ?? 'en').trim();
    return AUDIO_DUBBING_LANGUAGES.some((l) => l.code === lang) ? lang : 'en';
  });
  const [dialogueEnhancement, setDialogueEnhancement] = useState<AudioDialogueEnhancement>(() => {
    const rawDub = data.params?.dubbing_config as Record<string, unknown> | undefined;
    const enh = String(rawDub?.dialogue_enhancement ?? data.params?.dialogue_enhancement ?? 'off')
      .trim()
      .toLowerCase();
    return enh === 'low' || enh === 'medium' || enh === 'high' ? enh : 'off';
  });
  const [includeVideo, setIncludeVideo] = useState<boolean>(() => {
    if (data.params?.include_video !== undefined) {
      return Boolean(data.params.include_video);
    }
    return resolveAudioPurposeFromParams(data.params, data.model) === 'dubbing';
  });
  const [voiceCloneId, setVoiceCloneId] = useState<string>(() =>
    String(data.params?.voice_clone_id ?? '').trim(),
  );
  const [speakerSlotId, setSpeakerSlotId] = useState<string>(() =>
    String(data.params?.speaker_id ?? '').trim(),
  );
  const [emotion, setEmotion] = useState<MinimaxSpeechEmotion>(() =>
    resolveAudioEmotionFromParams(data.params),
  );
  const [isInstrumental, setIsInstrumental] = useState<boolean>(() =>
    Boolean(data.params?.is_instrumental),
  );
  const [voiceClones, setVoiceClones] = useState<VoiceCloneRecord[]>([]);
  const [voiceClonesLoading, setVoiceClonesLoading] = useState(false);
  const voiceClonesLoadedRef = useRef(false);
  const fetchedMissingCloneIdsRef = useRef<Set<string>>(new Set());
  const [iclOverwritePending, setIclOverwritePending] = useState<{
    slotId: string;
    existingName: string;
    trainCount: number;
    maxTrainCount: number;
    remainingCount: number;
  } | null>(null);
  const activeAuditionId = useAudioPlaybackStore((s) => (s.isPlaying ? s.activeNodeId : null));

  // Popovers & menus
  const [modelMenuOpen, setModelMenuOpen] = useState(false);
  const [purposeMenuOpen, setPurposeMenuOpen] = useState(false);
  const [voiceMenuOpen, setVoiceMenuOpen] = useState(false);
  const [emotionMenuOpen, setEmotionMenuOpen] = useState(false);
  const [customVoiceInput, setCustomVoiceInput] = useState('');
  const [langMenuOpen, setLangMenuOpen] = useState(false);
  const [settingsMenuOpen, setSettingsMenuOpen] = useState(false);
  const [pinMenuOpen, setPinMenuOpen] = useState(false);
  const [versionMenuOpen, setVersionMenuOpen] = useState(false);
  const [ctxMenuPos, setCtxMenuPos] = useState<{ x: number; y: number } | null>(null);
  const [savedFlag, setSavedFlag] = useState(false);
  const [isDragOver, setIsDragOver] = useState(false);
  const [bindCharMenuOpen, setBindCharMenuOpen] = useState(false);
  const [bindCharMenuPos, setBindCharMenuPos] = useState<{ top: number; left: number } | null>(
    null,
  );
  const [bindingCharId, setBindingCharId] = useState<string | null>(null);

  const nodeRootRef = useRef<HTMLDivElement | null>(null);
  const ctxMenuRef = useRef<HTMLDivElement | null>(null);
  const bindCharBtnRef = useRef<HTMLButtonElement | null>(null);
  const bindCharMenuRef = useRef<HTMLDivElement | null>(null);
  const promptInputRef = useRef<HTMLTextAreaElement | null>(null);
  const lyricsInputRef = useRef<HTMLTextAreaElement | null>(null);
  const fileUploadInputRef = useRef<HTMLInputElement | null>(null);
  const preservedDubbingCfgRef = useRef<Record<string, unknown> | null>(
    data.params?.dubbing_config &&
      typeof data.params.dubbing_config === 'object' &&
      !Array.isArray(data.params.dubbing_config)
      ? { ...(data.params.dubbing_config as Record<string, unknown>) }
      : null,
  );

  const isAudio15 = isSeedAudio15Model(selectedModel);
  const isVoiceClone = isVoiceCloneAudioModel(selectedModel);
  const isMiniMaxSpeech = isMiniMaxSpeechModel(selectedModel);
  const isMiniMaxMusic = isMiniMaxMusicModel(selectedModel);
  const audioCaps = getAudioModelCapabilities(selectedModel);
  const isVolcIcl = isVolcengineIcl20Model(selectedModel);
  const isQwen3Vc = isQwen3TtsVcModel(selectedModel);
  const isCosyVoiceVc = isCosyVoiceAudioModel(selectedModel);
  const isSeparateMode = isAudio15 && purpose === 'separate';
  const isDubbingMode = isAudio15 && purpose === 'dubbing';
  const supportsFormatSelect = !isQwen3Vc && !isMiniMaxMusic;
  const availableFormatOptions =
    isCosyVoiceVc || isMiniMaxSpeech || isMiniMaxMusic
      ? AUDIO_FORMAT_OPTIONS.filter((f) => f.id !== 'ogg_opus')
      : AUDIO_FORMAT_OPTIONS;
  const effectiveAudioFormat: AudioFormat = isQwen3Vc
    ? 'wav'
    : isMiniMaxMusic
      ? 'mp3'
      : (isCosyVoiceVc || isMiniMaxSpeech) && audioFormat === 'ogg_opus'
        ? 'wav'
        : audioFormat;
  const supportsSpeedSlider =
    !isSeparateMode && !isDubbingMode && !isQwen3Vc && !isMiniMaxMusic;
  const supportsPitchSlider =
    !isSeparateMode && !isDubbingMode && !isQwen3Vc && !isVolcIcl && !isMiniMaxMusic;
  const supportsVolumeSlider =
    !isSeparateMode && !isDubbingMode && !isQwen3Vc && !isMiniMaxMusic;
  const hasAnyTuningSlider = supportsSpeedSlider || supportsPitchSlider || supportsVolumeSlider;
  const activeAudioLeftItems =
    isMiniMaxSpeech || isMiniMaxMusic
      ? AUDIO_VOICE_LEFT_CONTEXT_ITEMS.filter((it) => it.modality === 'text')
      : isVoiceClone
        ? AUDIO_VOICE_LEFT_CONTEXT_ITEMS
        : isSeparateMode
          ? AUDIO_SEPARATE_LEFT_CONTEXT_ITEMS
          : isDubbingMode
            ? AUDIO_DUBBING_LEFT_CONTEXT_ITEMS
            : isAudio15
              ? AUDIO_SEED15_LEFT_CONTEXT_ITEMS
              : purpose === 'voice'
                ? AUDIO_VOICE_LEFT_CONTEXT_ITEMS
                : AUDIO_MUSIC_LEFT_CONTEXT_ITEMS;
  const allowedAudioRefModalities = activeAudioLeftItems.map((it) => it.modality);

  const {
    atMatch,
    setAtMatch,
    atActiveIdx,
    setAtActiveIdx,
    mentionCandidates,
    handlePromptChange,
    handlePromptClick,
    handlePromptKeyUp,
    handleMentionKeyDown,
    insertMentionCandidate,
  } = useNodeMention({
    nodeId: id,
    localPrompt,
    setLocalPrompt: setUserPrompt,
    promptInputRef,
    allowedModalities: allowedAudioRefModalities,
  });

  const { dictating, toggleDictation, stopDictation } = useNodeSpeechDictation({
    getCurrentPrompt: () => localPromptRef.current,
    onTranscript: setUserPrompt,
    focusElement: () => promptInputRef.current?.focus(),
  });

  useEffect(() => {
    if (document.activeElement !== promptInputRef.current) {
      const serverPrompt = data.prompt ?? '';
      promptDirtyRef.current = false;
      localPromptRef.current = serverPrompt;
      setLocalPrompt(serverPrompt);
    }
  }, [data.prompt]);

  useEffect(() => {
    setSelectedModel(resolveCanonicalNodeModel('audio', data.model));
  }, [data.model]);

  useEffect(() => {
    const nextPurpose = resolveAudioPurposeFromParams(data.params, data.model, {
      output: (data.output as Record<string, unknown> | undefined) ?? null,
      title: data.title,
      prompt: data.prompt,
    });
    const canonM = resolveCanonicalNodeModel('audio', data.model);
    const rawVoice = resolveAudioVoiceFromParams(data.params);
    setPurpose(nextPurpose);
    setVoiceId(isVoiceCloneAudioModel(canonM) && rawVoice === 'auto' ? '' : rawVoice);
    setVoiceCloneId(String(data.params?.voice_clone_id ?? '').trim());
    setSpeakerSlotId(String(data.params?.speaker_id ?? '').trim());
    setEmotion(resolveAudioEmotionFromParams(data.params));
    setIsInstrumental(Boolean(data.params?.is_instrumental));
    if (document.activeElement !== lyricsInputRef.current) {
      const serverLyrics = typeof data.params?.lyrics === 'string' ? data.params.lyrics : '';
      lyricsDirtyRef.current = false;
      localLyricsRef.current = serverLyrics;
      setLocalLyrics(serverLyrics);
    }
    setAudioFormat(
      AUDIO_FORMAT_OPTIONS.some((f) => f.id === data.params?.format)
        ? (data.params?.format as AudioFormat)
        : 'wav',
    );
    setSpeedRatio(Number(data.params?.speed_ratio ?? 1.0));
    setPitch(Number(data.params?.pitch ?? 0));
    setVolumeRatio(Number(data.params?.volume_ratio ?? 1.0));
    setSubtitlesOn(Boolean(data.params?.subtitles ?? false));
    const rawDub =
      data.params?.dubbing_config &&
      typeof data.params.dubbing_config === 'object' &&
      !Array.isArray(data.params.dubbing_config)
        ? (data.params.dubbing_config as Record<string, unknown>)
        : undefined;
    if (rawDub && Object.keys(rawDub).length > 0) {
      preservedDubbingCfgRef.current = { ...rawDub };
    }
    const rawLang =
      rawDub?.target_language ??
      data.params?.target_language ??
      preservedDubbingCfgRef.current?.target_language;
    if (rawLang !== undefined && rawLang !== null) {
      const nextLang = String(rawLang).trim();
      if (AUDIO_DUBBING_LANGUAGES.some((l) => l.code === nextLang)) {
        setTargetLanguage(nextLang);
      }
    }
    const rawEnh =
      rawDub?.dialogue_enhancement ??
      data.params?.dialogue_enhancement ??
      preservedDubbingCfgRef.current?.dialogue_enhancement;
    if (rawEnh !== undefined && rawEnh !== null) {
      const nextEnh = String(rawEnh).trim().toLowerCase();
      setDialogueEnhancement(
        nextEnh === 'low' || nextEnh === 'medium' || nextEnh === 'high' ? nextEnh : 'off',
      );
    }
    if (data.params?.include_video !== undefined) {
      setIncludeVideo(Boolean(data.params.include_video));
    } else {
      setIncludeVideo(nextPurpose === 'dubbing');
    }
  }, [data.params, data.model]);

  useEffect(() => {
    if (!isSingleSelected || data.locked || lockedByAgent) {
      setModelMenuOpen(false);
      setPurposeMenuOpen(false);
      setVoiceMenuOpen(false);
      setEmotionMenuOpen(false);
      setLangMenuOpen(false);
      setSettingsMenuOpen(false);
      setAtMatch(null);
      setPinMenuOpen(false);
      setIclOverwritePending(null);
    }
  }, [isSingleSelected, data.locked, lockedByAgent, setAtMatch]);

  const anyMenuOpen =
    modelMenuOpen ||
    purposeMenuOpen ||
    voiceMenuOpen ||
    emotionMenuOpen ||
    langMenuOpen ||
    settingsMenuOpen ||
    Boolean(atMatch && mentionCandidates.length > 0) ||
    pinMenuOpen ||
    versionMenuOpen ||
    bindCharMenuOpen ||
    leftBranchOpen ||
    rightBranchOpen ||
    Boolean(ctxMenuPos);

  useEscapeLayer(
    anyMenuOpen,
    () => {
      setModelMenuOpen(false);
      setPurposeMenuOpen(false);
      setVoiceMenuOpen(false);
      setEmotionMenuOpen(false);
      setLangMenuOpen(false);
      setSettingsMenuOpen(false);
      setAtMatch(null);
      setPinMenuOpen(false);
      setVersionMenuOpen(false);
      setBindCharMenuOpen(false);
      setLeftBranchOpen(false);
      setRightBranchOpen(false);
      setCtxMenuPos(null);
    },
    LAYERS.INLINE_POPOVER,
  );

  useEffect(() => {
    if (!anyMenuOpen) return;
    const onDown = (e: PointerEvent) => {
      const target = e.target as HTMLElement | null;
      if (!target) return;
      if (ctxMenuRef.current?.contains(target)) return;
      if (bindCharMenuRef.current?.contains(target) || bindCharBtnRef.current?.contains(target)) {
        return;
      }
      const popEl = target.closest?.('[data-lumen-popover]') as HTMLElement | null;
      const branchBtnEl = target.closest?.('[data-lumen-branch-btn]') as HTMLElement | null;
      const branchSide = branchBtnEl?.getAttribute('data-lumen-branch-btn');
      const insideKey =
        popEl?.getAttribute('data-lumen-popover') ??
        (branchSide ? `${branchSide}-branch` : null);
      const popNode =
        popEl?.getAttribute('data-lumen-popover-node') ??
        branchBtnEl?.getAttribute('data-lumen-branch-node');
      const sameNodeBranch = !popNode || popNode === id;
      if (insideKey !== 'model') setModelMenuOpen(false);
      if (insideKey !== 'purpose') setPurposeMenuOpen(false);
      if (insideKey !== 'voice') setVoiceMenuOpen(false);
      if (insideKey !== 'emotion') setEmotionMenuOpen(false);
      if (insideKey !== 'lang') setLangMenuOpen(false);
      if (insideKey !== 'audio-settings') setSettingsMenuOpen(false);
      if (insideKey !== 'at-ref') setAtMatch(null);
      if (insideKey !== 'pin') setPinMenuOpen(false);
      if (insideKey !== 'version') setVersionMenuOpen(false);
      if (insideKey !== 'bind-char') setBindCharMenuOpen(false);
      if (insideKey !== 'left-branch' || !sameNodeBranch) setLeftBranchOpen(false);
      if (insideKey !== 'right-branch' || !sameNodeBranch) setRightBranchOpen(false);
      setCtxMenuPos(null);
    };
    window.addEventListener('pointerdown', onDown, true);
    return () => {
      window.removeEventListener('pointerdown', onDown, true);
    };
  }, [anyMenuOpen, id, setAtMatch]);

  const pinColors = resolveNodePinColors(data);
  const versions = data.output?.versions ?? [];
  const rawOutputMeta = data.output as Record<string, unknown> | undefined;
  const versionsCount =
    typeof rawOutputMeta?.versions_count === 'number' ? rawOutputMeta.versions_count : undefined;
  const versionsTrimmed = Boolean(rawOutputMeta?.versions_trimmed);
  const activeVersion = data.output?.active_version ?? versions.length;
  const activeVerItem =
    versions.find((v) => v.version === activeVersion) ?? versions[versions.length - 1];

  const isUploadedAudio =
    hasAudio &&
    (Boolean(data.params?.is_uploaded) ||
      Boolean(
        activeVerItem?.prompt &&
          /^(本地上传|拖入上传|粘贴上传|上传素材):/.test(activeVerItem.prompt),
      ));

  const canMutateNode = canEditActiveCanvas && !data.locked && !lockedByAgent;

  const canEditAudioDictation =
    canEditActiveCanvas &&
    !data.locked &&
    !lockedByAgent &&
    isSingleSelected &&
    !leftBranchOpen &&
    !rightBranchOpen &&
    !isUploadedAudio &&
    !refPick.active &&
    !isDubbingMode;

  const bottomComposerPresence = usePresence(
    canEditActiveCanvas &&
      !data.locked &&
      !lockedByAgent &&
      isSingleSelected &&
      !leftBranchOpen &&
      !rightBranchOpen &&
      !isUploadedAudio &&
      !refPick.active,
    160,
  );
  const bottomToolbarRef = useRef<HTMLDivElement | null>(null);
  const toolbarLayout = useToolbarViewportLayout(
    bottomComposerPresence.mounted && !dragging,
    bottomToolbarRef,
  );
  const menuPopDirectionCls =
    toolbarLayout.nearTopViewport && !toolbarLayout.nearBottomViewport
      ? 'lumen-anim-popover-tl top-full mt-1.5'
      : 'lumen-anim-popover-up-left bottom-full mb-1.5';

  const plannedAudioPromptText = (localPrompt || data.prompt || '').trim();
  const rawAudioDataRec = data as unknown as Record<string, unknown>;
  const rawAudioCfgRec =
    rawAudioDataRec.config && typeof rawAudioDataRec.config === 'object'
      ? (rawAudioDataRec.config as Record<string, unknown>)
      : null;
  const audioSkipReason = String(
    runtime?.lastSkipReason ??
      rawAudioCfgRec?.last_skip_reason ??
      rawAudioDataRec.last_skip_reason ??
      data.params?.last_skip_reason ??
      '',
  ).trim();
  const audioSkipReasonTip =
    audioSkipReason === 'cancelled'
      ? '该节点上次生成已手动放弃，随时可点击重新生成'
      : audioSkipReason === 'skipped'
        ? '该节点在确认卡片中已跳过，随时可点击生成'
        : audioSkipReason || undefined;
  const isAudioExplicitSkipped =
    Boolean(audioSkipReason) ||
    (runtime?.status as string) === 'skipped' ||
    Boolean(runtime?.message && runtime.message.includes('跳过'));
  const isPlannedOrSkippedEmptyAudio =
    !hasAudio &&
    !isBusy &&
    Boolean(plannedAudioPromptText) &&
    (isAudioExplicitSkipped ||
      data.executionMode !== 'manual' ||
      Boolean(data.agentName) ||
      Boolean(data.params?.planned_by_agent));

  useEffect(() => {
    if (!canEditAudioDictation || isLowDetail) {
      stopDictation({ discardPending: true });
    }
  }, [canEditAudioDictation, isLowDetail, stopDictation]);

  const rawOutRec = (data.output ?? {}) as Record<string, unknown>;
  const outputVoiceCloneId =
    typeof rawOutRec.voice_clone_id === 'string' ? rawOutRec.voice_clone_id.trim() : '';

  const refreshVoiceClones = () => {
    setVoiceClonesLoading(true);
    void fetchVoiceClonesShared(true)
      .then((list) => {
        voiceClonesLoadedRef.current = true;
        setVoiceClones(list);
      })
      .catch(() => {
        // Silent degrade if user hasn't enrolled any clones or backend endpoint unavailable
      })
      .finally(() => {
        setVoiceClonesLoading(false);
      });
  };

  const effectiveLookupCloneId = outputVoiceCloneId || voiceCloneId;
  const needsVoiceCloneMetadata = Boolean(
    isVoiceClone || outputVoiceCloneId || voiceCloneId,
  );

  useEffect(() => {
    if (!authUserId || !needsVoiceCloneMetadata) return;
    const cardNeedsLookup = hasAudio && !isLowDetail;
    if (!bottomComposerPresence.mounted && !voiceMenuOpen && !cardNeedsLookup) return;
    const missingCloneIdToFetch =
      voiceClonesLoadedRef.current &&
      effectiveLookupCloneId &&
      !voiceClones.some((vc) => vc.id === effectiveLookupCloneId) &&
      !fetchedMissingCloneIdsRef.current.has(effectiveLookupCloneId)
        ? effectiveLookupCloneId
        : '';
    if (voiceClonesLoadedRef.current && !voiceMenuOpen && !missingCloneIdToFetch) return;
    let cancelled = false;
    let settled = false;
    if (missingCloneIdToFetch) {
      fetchedMissingCloneIdsRef.current.add(missingCloneIdToFetch);
    }
    setVoiceClonesLoading(true);
    void fetchVoiceClonesShared(voiceMenuOpen || Boolean(missingCloneIdToFetch))
      .then((list) => {
        settled = true;
        if (cancelled) return;
        voiceClonesLoadedRef.current = true;
        setVoiceClones(list);
      })
      .catch(() => {
        settled = true;
        // Ignore transient fetch errors
      })
      .finally(() => {
        if (!cancelled) setVoiceClonesLoading(false);
      });
    return () => {
      cancelled = true;
      if (!settled && missingCloneIdToFetch) {
        fetchedMissingCloneIdsRef.current.delete(missingCloneIdToFetch);
      }
    };
  }, [
    authUserId,
    needsVoiceCloneMetadata,
    hasAudio,
    isLowDetail,
    bottomComposerPresence.mounted,
    voiceMenuOpen,
    effectiveLookupCloneId,
    voiceClones,
  ]);

  const activeModelMeta =
    AUDIO_MODELS.find((m) => m.id === selectedModel) ??
    (isAudio15 ? AUDIO_MODELS[1] : AUDIO_MODELS[0]);
  const availablePurposeOptions = useMemo(() => {
    const filtered = AUDIO_PURPOSE_OPTIONS.filter((opt) =>
      isPurposeSupportedByAudioCaps(opt.id, audioCaps),
    );
    return filtered.length > 0 ? filtered : AUDIO_PURPOSE_OPTIONS.slice(0, 1);
  }, [audioCaps]);
  const activePurposeMeta =
    availablePurposeOptions.find((p) => p.id === purpose) ?? availablePurposeOptions[0];
  const ActivePurposeIcon = activePurposeMeta.Icon;

  const displayAudioPurpose: AudioPurpose =
    resolveSemanticAudioPurposeHint({
      output: rawOutRec,
      params: data.params ?? null,
      title: data.title,
      prompt: localPrompt || data.prompt,
    }) ?? purpose;
  const displayPurposeMeta =
    AUDIO_PURPOSE_OPTIONS.find((p) => p.id === displayAudioPurpose) ?? activePurposeMeta;
  const activeLangMeta =
    AUDIO_DUBBING_LANGUAGES.find((l) => l.code === targetLanguage) ?? AUDIO_DUBBING_LANGUAGES[0];
  const activeEmotionMeta =
    MINIMAX_SPEECH_EMOTIONS.find((e) => e.id === emotion) ?? MINIMAX_SPEECH_EMOTIONS[0];
  const modelVoiceOptions = useMemo(
    () => getVoiceOptionsForAudioModel(selectedModel),
    [selectedModel],
  );

  const activeCloneRecord = useMemo(() => {
    if (!effectiveLookupCloneId && !voiceId) return null;
    return (
      voiceClones.find(
        (vc) =>
          (effectiveLookupCloneId && vc.id === effectiveLookupCloneId) ||
          (voiceId && (vc.id === voiceId || vc.vendor_voice_id === voiceId)),
      ) ?? null
    );
  }, [voiceClones, effectiveLookupCloneId, voiceId]);

  const activeVoiceMeta =
    modelVoiceOptions.find((v) => v.id === voiceId) ??
    ALL_AUDIO_VOICE_OPTIONS.find((v) => v.id === voiceId);
  const hasCustomVcVoice = Boolean(
    voiceId && voiceId !== 'auto' && !ALL_AUDIO_VOICE_OPTIONS.some((o) => o.id === voiceId),
  );
  const activeVoiceLabel = isVoiceClone
    ? activeCloneRecord
      ? activeCloneRecord.name
      : speakerSlotId
        ? speakerSlotId
        : voiceCloneId
          ? voiceCloneId
          : hasCustomVcVoice
            ? voiceId
            : '我的复刻音色'
    : !voiceId || voiceId === 'auto'
      ? '自动音色'
      : activeVoiceMeta
        ? activeVoiceMeta.label
        : voiceId;

  const activeTrackType = String(
    activeVerItem?.track_type ?? data.output?.track_type ?? rawOutRec.track_type ?? '',
  )
    .trim()
    .toLowerCase();
  const activeTrackDesc = String(
    activeVerItem?.track_description ??
      data.output?.track_description ??
      rawOutRec.track_description ??
      '',
  ).trim();
  const stemTypeLabel = activeTrackType ? AUDIO_STEM_TYPE_LABELS[activeTrackType] ?? activeTrackType : '';
  const stemBadgeText = activeTrackDesc || stemTypeLabel;

  // O(1) incoming media presence cached on (graphMetaVersion, incomingEdges) (0 drag-frame scans & 0 unrelated cascade re-renders!)
  const incomingSigCacheRef = useRef<{
    nodeId: string;
    metaVer: number;
    edgesRef: LumenEdge[];
    sig: string;
  }>({
    nodeId: '',
    metaVer: -1,
    edgesRef: EMPTY_AUDIO_INCOMING_EDGES,
    sig: '',
  });
  const incomingMediaSig = useCanvasStore((s) => {
    const edges = s.incomingEdgesByTarget[id];
    if (!edges || edges.length === 0) return '';
    const cache = incomingSigCacheRef.current;
    if (
      cache.nodeId === id &&
      cache.metaVer === s.graphMetaVersion &&
      cache.edgesRef === edges
    ) {
      return cache.sig;
    }
    let neededIds: Set<string> | null = null;
    let edgesPart = '';
    for (let i = 0; i < edges.length; i += 1) {
      const e = edges[i];
      if (isDerivedEdge(e)) continue;
      if (!neededIds) neededIds = new Set<string>();
      neededIds.add(e.source);
      edgesPart += `${e.id}:${e.source};`;
    }
    if (!neededIds || neededIds.size === 0) {
      incomingSigCacheRef.current = {
        nodeId: id,
        metaVer: s.graphMetaVersion,
        edgesRef: edges,
        sig: '',
      };
      return '';
    }
    let nodesPart = '';
    let matched = 0;
    const nodes = s.nodes;
    for (let i = 0; i < nodes.length; i += 1) {
      const n = nodes[i];
      if (!neededIds.has(n.id)) continue;
      matched += 1;
      if (n.type === 'mediaNode') {
        const out = n.data.output;
        const dur = out?.duration ?? n.data.params?.duration ?? '';
        nodesPart += `${n.id}:${n.data.modality}:${n.data.title ?? ''}:${out?.url ?? ''}:${out?.asset_id ?? ''}:${String(dur)};`;
      }
      if (matched >= neededIds.size) break;
    }
    const sig = `${edgesPart}#${nodesPart}`;
    incomingSigCacheRef.current = {
      nodeId: id,
      metaVer: s.graphMetaVersion,
      edgesRef: edges,
      sig,
    };
    return sig;
  });
  const {
    hasUpstreamImageRef,
    hasUpstreamVideoRef,
    hasUpstreamAudioRef,
    upstreamAudioRefCount,
    upstreamAudioMaxDurationSec,
    upstreamAudioInfo,
  } = useMemo(() => {
    if (!incomingMediaSig) {
      return {
        hasUpstreamImageRef: false,
        hasUpstreamVideoRef: false,
        hasUpstreamAudioRef: false,
        upstreamAudioRefCount: 0,
        upstreamAudioMaxDurationSec: 0,
        upstreamAudioInfo: null as {
          nodeId: string;
          title: string;
          url: string;
          assetId?: string;
          duration?: number;
        } | null,
      };
    }
    const storeState = useCanvasStore.getState();
    const rawIncomingEdges = storeState.incomingEdgesByTarget[id] ?? EMPTY_AUDIO_INCOMING_EDGES;
    const activeIncomingEdges = rawIncomingEdges.filter((e) => !isDerivedEdge(e));
    if (activeIncomingEdges.length === 0) {
      return {
        hasUpstreamImageRef: false,
        hasUpstreamVideoRef: false,
        hasUpstreamAudioRef: false,
        upstreamAudioRefCount: 0,
        upstreamAudioMaxDurationSec: 0,
        upstreamAudioInfo: null as {
          nodeId: string;
          title: string;
          url: string;
          assetId?: string;
          duration?: number;
        } | null,
      };
    }
    const neededIds = new Set(activeIncomingEdges.map((e) => e.source));
    const nodes = storeState.nodes;
    let hasImg = false;
    let hasVid = false;
    let hasAud = false;
    let audCount = 0;
    let maxDur = 0;
    let firstAudInfo: {
      nodeId: string;
      title: string;
      url: string;
      assetId?: string;
      duration?: number;
    } | null = null;
    let matched = 0;
    for (let i = 0; i < nodes.length; i += 1) {
      const n = nodes[i];
      if (!neededIds.has(n.id)) continue;
      matched += 1;
      if (n.type === 'mediaNode') {
        if (n.data.modality === 'image') hasImg = true;
        else if (n.data.modality === 'video') hasVid = true;
        else if (n.data.modality === 'audio') {
          hasAud = true;
          audCount += 1;
          const d = Number(n.data.output?.duration ?? n.data.params?.duration ?? 0);
          if (Number.isFinite(d) && d > maxDur) maxDur = d;
          if (!firstAudInfo) {
            firstAudInfo = {
              nodeId: n.id,
              title: n.data.title || '参考音频',
              url: n.data.output?.url || '',
              assetId: n.data.output?.asset_id,
              duration: Number.isFinite(d) && d > 0 ? d : undefined,
            };
          }
        }
      }
      if (matched >= neededIds.size) break;
    }
    return {
      hasUpstreamImageRef: hasImg,
      hasUpstreamVideoRef: hasVid,
      hasUpstreamAudioRef: hasAud,
      upstreamAudioRefCount: audCount,
      upstreamAudioMaxDurationSec: isSeparateMode ? maxDur : 0,
      upstreamAudioInfo: firstAudInfo,
    };
  }, [id, incomingMediaSig, isSeparateMode]);

  const defaultIclSpeakerId = useRuntimeStore(
    (s) => s.providerStatus.volcengineIclSpeakerId?.trim() ?? '',
  );
  const effectiveIclTargetSlot = isVolcIcl
    ? speakerSlotId.trim() ||
      (activeCloneRecord?.provider === 'volcengine'
        ? activeCloneRecord.vendor_voice_id?.trim() || ''
        : '') ||
      defaultIclSpeakerId
    : '';

  useEffect(() => {
    setIclOverwritePending(null);
  }, [selectedModel, speakerSlotId, voiceCloneId, upstreamAudioInfo?.nodeId, hasUpstreamAudioRef]);

  const matchedCachedCloneForRef = useMemo(() => {
    if (!isVoiceClone || !upstreamAudioInfo) return null;
    const canonSel = resolveCanonicalNodeModel('audio', selectedModel);
    return (
      voiceClones.find((vc) => {
        if (vc.status !== 'ready') return false;
        const sameModel =
          resolveCanonicalNodeModel('audio', vc.model_spec || vc.target_model) === canonSel;
        if (!sameModel) return false;
        if (
          isVolcIcl &&
          effectiveIclTargetSlot &&
          vc.vendor_voice_id?.trim() !== effectiveIclTargetSlot
        ) {
          return false;
        }
        if (upstreamAudioInfo.assetId && vc.source_asset_id === upstreamAudioInfo.assetId) {
          return true;
        }
        if (upstreamAudioInfo.url && vc.source_audio_url === upstreamAudioInfo.url) {
          return true;
        }
        return false;
      }) ?? null
    );
  }, [isVoiceClone, isVolcIcl, effectiveIclTargetSlot, upstreamAudioInfo, voiceClones, selectedModel]);

  const { matchingVoiceClones, otherModelVoiceClones } = useMemo(() => {
    if (!isVoiceClone) {
      return {
        matchingVoiceClones: voiceClones,
        otherModelVoiceClones: [] as VoiceCloneRecord[],
      };
    }
    const canonSel = resolveCanonicalNodeModel('audio', selectedModel);
    const matching: VoiceCloneRecord[] = [];
    const other: VoiceCloneRecord[] = [];
    for (const vc of voiceClones) {
      const vcCanon = resolveCanonicalNodeModel('audio', vc.model_spec || vc.target_model);
      if (vcCanon === canonSel) {
        matching.push(vc);
      } else {
        other.push(vc);
      }
    }
    other.sort((a, b) => {
      const aProv = a.provider === audioCaps.provider ? 0 : 1;
      const bProv = b.provider === audioCaps.provider ? 0 : 1;
      return aProv - bProv;
    });
    return { matchingVoiceClones: matching, otherModelVoiceClones: other };
  }, [isVoiceClone, voiceClones, selectedModel, audioCaps.provider]);
  const isSpeedLockedByVideo = isAudio15 && hasUpstreamVideoRef && includeVideo;
  const isVoiceLockedByImage = isAudio15 && hasUpstreamImageRef && !isSeparateMode && !isDubbingMode;

  useEffect(() => {
    if (isVoiceLockedByImage && voiceMenuOpen) {
      setVoiceMenuOpen(false);
    }
  }, [isVoiceLockedByImage, voiceMenuOpen]);

  const isDefaultTuning =
    (!supportsSpeedSlider || isSpeedLockedByVideo || speedRatio === 1.0) &&
    (!supportsPitchSlider || pitch === 0) &&
    (!supportsVolumeSlider || volumeRatio === 1.0) &&
    !subtitlesOn &&
    (!isDubbingMode || dialogueEnhancement === 'off');
  const tuningSummary = isSeparateMode
    ? effectiveAudioFormat.toUpperCase()
    : isQwen3Vc
      ? subtitlesOn
        ? 'WAV · 字幕'
        : 'WAV'
      : isMiniMaxMusic
        ? subtitlesOn
          ? 'MP3 · 字幕'
          : 'MP3'
        : isDubbingMode
        ? [
            dialogueEnhancement !== 'off' ? `人声增强:${dialogueEnhancement}` : '',
            includeVideo ? '含视频' : '',
            subtitlesOn ? '双语字幕' : '',
          ]
            .filter(Boolean)
            .join(' · ') || effectiveAudioFormat.toUpperCase()
        : isDefaultTuning
          ? '自适应'
          : [
              supportsSpeedSlider && !isSpeedLockedByVideo && speedRatio !== 1.0
                ? `${speedRatio.toFixed(1)}x`
                : '',
              supportsPitchSlider && pitch !== 0 ? `音调${pitch > 0 ? '+' : ''}${pitch}` : '',
              subtitlesOn ? '字幕' : '',
            ]
              .filter(Boolean)
              .join(' · ') || effectiveAudioFormat.toUpperCase();

  const rawSubtitleText =
    typeof (data.output as Record<string, unknown> | undefined)?.subtitle_text === 'string'
      ? String((data.output as Record<string, unknown>).subtitle_text).trim()
      : '';
  const transcriptPreview = (
    rawSubtitleText ||
    activeVerItem?.transcript ||
    data.output?.transcript ||
    data.output?.text ||
    activeVerItem?.text ||
    data.prompt ||
    ''
  ).trim();

  const upstreamRefs = useUpstreamNodeRefs(id, isSingleSelected);

  const buildCleanAudioParams = (opts: {
    base?: Record<string, unknown>;
    nextModel?: string;
    nextPurpose?: AudioPurpose;
    nextVoice?: string;
    nextVoiceCloneId?: string | null;
    nextVoiceRefAudioUrl?: string | null;
    nextSpeakerId?: string | null;
    nextFormat?: AudioFormat;
    nextSpeed?: number;
    nextPitch?: number;
    nextVolume?: number;
    nextSubtitles?: boolean;
    nextLang?: string;
    nextEnh?: AudioDialogueEnhancement;
    nextIncludeVideo?: boolean;
    nextEmotion?: MinimaxSpeechEmotion;
    nextIsInstrumental?: boolean;
    nextLyrics?: string;
    isRun?: boolean;
    liveHasVideoRef?: boolean;
    liveHasImageRef?: boolean;
  }): Record<string, unknown> => {
    const targetModel = opts.nextModel ?? selectedModel;
    const nextCaps = getAudioModelCapabilities(targetModel);
    const isNext15 = isSeedAudio15Model(targetModel);
    const isNextVoiceClone = isVoiceCloneAudioModel(targetModel);
    const isNextMiniMaxSpeech = isMiniMaxSpeechModel(targetModel);
    const isNextMiniMaxMusic = isMiniMaxMusicModel(targetModel);
    const rawNextPurpose = opts.nextPurpose ?? purpose;
    const effPurpose: AudioPurpose = isNextVoiceClone
      ? 'voice'
      : isPurposeSupportedByAudioCaps(rawNextPurpose, nextCaps)
        ? rawNextPurpose
        : pickDefaultPurposeForAudioCaps(nextCaps, isNext15);
    const effTaskType: 'dubbing' | 'separate' | 'generate' =
      isNext15 && effPurpose === 'dubbing'
        ? 'dubbing'
        : isNext15 && effPurpose === 'separate'
          ? 'separate'
          : 'generate';
    const rawEffVoice = opts.nextVoice ?? voiceId;
    const effVoiceProvider =
      rawEffVoice && rawEffVoice !== 'auto' ? getVoicePresetProvider(rawEffVoice) : null;
    const effVoice =
      !isNextVoiceClone && effVoiceProvider && effVoiceProvider !== nextCaps.provider
        ? 'auto'
        : rawEffVoice;
    const effVoiceCloneId =
      opts.nextVoiceCloneId !== undefined ? (opts.nextVoiceCloneId ?? '') : voiceCloneId;
    const effSpeakerId =
      opts.nextSpeakerId !== undefined ? (opts.nextSpeakerId ?? '') : speakerSlotId;
    const rawEffFormat = opts.nextFormat ?? audioFormat;
    const effFormat: AudioFormat = isQwen3TtsVcModel(targetModel)
      ? 'wav'
      : isNextMiniMaxMusic
        ? 'mp3'
        : (isCosyVoiceAudioModel(targetModel) || isNextMiniMaxSpeech) && rawEffFormat === 'ogg_opus'
          ? 'wav'
          : rawEffFormat;
    const effIncludeVideo = opts.nextIncludeVideo ?? includeVideo;
    const lockSpeed =
      opts.isRun &&
      isNext15 &&
      effTaskType === 'generate' &&
      Boolean(opts.liveHasVideoRef) &&
      effIncludeVideo;
    const effSpeed = lockSpeed ? 1.0 : (opts.nextSpeed ?? speedRatio);
    const effPitch = opts.nextPitch ?? pitch;
    const effVolume = opts.nextVolume ?? volumeRatio;
    const effSubtitles =
      effTaskType === 'separate' ? false : (opts.nextSubtitles ?? subtitlesOn);
    const effLang = opts.nextLang ?? targetLanguage;
    const effEnh = opts.nextEnh ?? dialogueEnhancement;
    const effEmotion = opts.nextEmotion ?? emotion;
    const effIsInstrumental = opts.nextIsInstrumental ?? isInstrumental;
    const effLyrics = opts.nextLyrics !== undefined ? opts.nextLyrics : localLyricsRef.current;

    const baseDubbingCfg =
      opts.base?.dubbing_config &&
      typeof opts.base.dubbing_config === 'object' &&
      !Array.isArray(opts.base.dubbing_config)
        ? (opts.base.dubbing_config as Record<string, unknown>)
        : null;
    if (baseDubbingCfg && Object.keys(baseDubbingCfg).length > 0) {
      preservedDubbingCfgRef.current = { ...baseDubbingCfg };
    }
    const prevDubbingCfg = baseDubbingCfg ?? preservedDubbingCfgRef.current;

    const nextParams: Record<string, unknown> = { ...(opts.base ?? {}) };
    delete nextParams.target_language;
    delete nextParams.dialogue_enhancement;
    delete nextParams.dubbing_config;
    delete nextParams.include_video;
    delete nextParams.audio_task_type;
    delete nextParams.confirm_overwrite;
    if (opts.isRun) {
      delete nextParams.voice_id;
      delete nextParams.voice_type;
      delete nextParams.speaker;
      delete nextParams.voice;
    }

    nextParams.purpose = effPurpose;
    nextParams.audio_task_type = effTaskType;
    nextParams.format = effFormat;
    nextParams.speed_ratio = effSpeed;
    nextParams.pitch = effPitch;
    nextParams.volume_ratio = effVolume;
    nextParams.subtitles = effSubtitles;

    if (isNextVoiceClone || !isNext15 || effTaskType === 'separate') {
      delete nextParams.reference_videos;
      delete nextParams.reference_video_url;
    } else if (
      effTaskType === 'dubbing' &&
      Array.isArray(nextParams.reference_videos) &&
      nextParams.reference_videos.length > 1
    ) {
      nextParams.reference_videos = nextParams.reference_videos.slice(0, 1);
    }

    if (
      isNextVoiceClone ||
      isNextMiniMaxSpeech ||
      isNextMiniMaxMusic ||
      (!isNext15 && effPurpose === 'voice') ||
      effTaskType === 'separate' ||
      effTaskType === 'dubbing'
    ) {
      delete nextParams.reference_images;
      delete nextParams.reference_image_url;
      delete nextParams.image_url;
    }

    if (
      effTaskType === 'dubbing' ||
      isNextMiniMaxSpeech ||
      isNextMiniMaxMusic ||
      (!isNext15 && !isNextVoiceClone && effPurpose !== 'voice')
    ) {
      delete nextParams.reference_audios;
      delete nextParams.reference_audio_urls;
      delete nextParams.reference_audio_url;
    } else if (isNextVoiceClone || effTaskType === 'separate') {
      if (
        Array.isArray(nextParams.reference_audios) &&
        nextParams.reference_audios.length > MAX_AUDIO_REFS_FOR_VOICE_CLONE
      ) {
        nextParams.reference_audios = nextParams.reference_audios.slice(
          0,
          MAX_AUDIO_REFS_FOR_VOICE_CLONE,
        );
      }
      if (
        Array.isArray(nextParams.reference_audio_urls) &&
        nextParams.reference_audio_urls.length > MAX_AUDIO_REFS_FOR_VOICE_CLONE
      ) {
        nextParams.reference_audio_urls = nextParams.reference_audio_urls.slice(
          0,
          MAX_AUDIO_REFS_FOR_VOICE_CLONE,
        );
      }
    } else if (!isNext15 && effPurpose === 'voice') {
      if (
        Array.isArray(nextParams.reference_audios) &&
        nextParams.reference_audios.length > MAX_AUDIO_REFS_FOR_AUDIO_CLONE
      ) {
        nextParams.reference_audios = nextParams.reference_audios.slice(
          0,
          MAX_AUDIO_REFS_FOR_AUDIO_CLONE,
        );
      }
      if (
        Array.isArray(nextParams.reference_audio_urls) &&
        nextParams.reference_audio_urls.length > MAX_AUDIO_REFS_FOR_AUDIO_CLONE
      ) {
        nextParams.reference_audio_urls = nextParams.reference_audio_urls.slice(
          0,
          MAX_AUDIO_REFS_FOR_AUDIO_CLONE,
        );
      }
    }

    if (isNextVoiceClone) {
      delete nextParams.voice_type;
      delete nextParams.speaker;
      delete nextParams.voice;
      if (effVoiceCloneId) {
        nextParams.voice_clone_id = effVoiceCloneId;
        delete nextParams.speaker_id;
        delete nextParams.voice_id;
      } else {
        delete nextParams.voice_clone_id;
        if (isVolcengineIcl20Model(targetModel) && effSpeakerId) {
          nextParams.speaker_id = effSpeakerId;
          delete nextParams.voice_id;
        } else {
          delete nextParams.speaker_id;
          const isBuiltinPreset = ALL_AUDIO_VOICE_OPTIONS.some((o) => o.id === effVoice);
          if (effVoice && !isBuiltinPreset && effVoice !== 'auto') {
            nextParams.voice_id = effVoice;
          } else {
            delete nextParams.voice_id;
          }
        }
      }
      if (opts.nextVoiceRefAudioUrl !== undefined) {
        if (opts.nextVoiceRefAudioUrl) {
          nextParams.voice_reference_audio_url = opts.nextVoiceRefAudioUrl;
        } else {
          delete nextParams.voice_reference_audio_url;
        }
      }
    } else {
      delete nextParams.voice_clone_id;
      delete nextParams.speaker_id;
      delete nextParams.voice_reference_audio_url;
      const suppressVoiceForTi2a = Boolean(
        opts.isRun && isNext15 && effTaskType === 'generate' && opts.liveHasImageRef,
      );
      const isPureMusicOrSfx = effPurpose === 'music' || effPurpose === 'sfx';
      if (opts.isRun) {
        nextParams.is_uploaded = false;
        if (
          !suppressVoiceForTi2a &&
          !isPureMusicOrSfx &&
          effPurpose === 'voice' &&
          effVoice &&
          effVoice !== 'auto'
        ) {
          nextParams.voice_id = effVoice;
        }
      } else {
        if (
          isPureMusicOrSfx ||
          !effVoice ||
          effVoice === 'auto' ||
          isVoiceLockedByImage ||
          opts.liveHasImageRef ||
          opts.nextVoice !== undefined
        ) {
          delete nextParams.voice_type;
          delete nextParams.speaker;
          delete nextParams.voice;
        }
        if (isPureMusicOrSfx) {
          delete nextParams.voice_id;
        } else {
          nextParams.voice_id = effVoice;
        }
      }
    }

    if (opts.isRun) {
      nextParams.is_uploaded = false;
    }

    const effectiveHasVideoRef =
      opts.liveHasVideoRef !== undefined ? opts.liveHasVideoRef : hasUpstreamVideoRef;
    if (
      isNext15 &&
      (effTaskType === 'dubbing' || (effTaskType !== 'separate' && effectiveHasVideoRef))
    ) {
      nextParams.include_video = effIncludeVideo;
    }

    if (effTaskType === 'dubbing') {
      nextParams.target_language = effLang;
      nextParams.dialogue_enhancement = effEnh;
      const mergedDubCfg = {
        ...(prevDubbingCfg ?? {}),
        target_language: effLang,
        dialogue_enhancement: effEnh,
      };
      preservedDubbingCfgRef.current = mergedDubCfg;
      nextParams.dubbing_config = mergedDubCfg;
    }

    if (isNextMiniMaxSpeech) {
      if (effEmotion && effEmotion !== 'auto') {
        nextParams.emotion = effEmotion;
      } else {
        delete nextParams.emotion;
      }
    } else {
      delete nextParams.emotion;
    }

    if (isNextMiniMaxMusic) {
      nextParams.is_instrumental = Boolean(effIsInstrumental);
      if (!effIsInstrumental && effLyrics.trim()) {
        nextParams.lyrics = effLyrics;
      } else {
        delete nextParams.lyrics;
      }
    } else {
      delete nextParams.is_instrumental;
      delete nextParams.lyrics;
    }

    return nextParams;
  };

  const cleanupIncompatibleIncomingEdges = (
    targetModel: string,
    nextPurpose: AudioPurpose,
    reasonKind: 'model' | 'purpose',
    targetLabel: string,
  ) => {
    const nextIs15 = isSeedAudio15Model(targetModel);
    const nextIsVoiceClone = isVoiceCloneAudioModel(targetModel);
    const nextIsMiniMaxTextOnly =
      isMiniMaxSpeechModel(targetModel) || isMiniMaxMusicModel(targetModel);
    const state = useCanvasStore.getState();
    const nodeById = new Map(state.nodes.map((n) => [n.id, n]));
    const incoming = state.edges.filter((e) => e.target === id && !isDerivedEdge(e));
    if (incoming.length === 0) return;

    const toRemoveIds: string[] = [];
    const removedKinds = new Set<string>();
    let keptAudCount = 0;
    let keptVidCount = 0;

    for (const edge of incoming) {
      const src = nodeById.get(edge.source);
      if (!src || src.type !== 'mediaNode') continue;
      const srcMod = src.data.modality;

      if (nextIsMiniMaxTextOnly) {
        if (srcMod === 'audio' || srcMod === 'video' || srcMod === 'image') {
          toRemoveIds.push(edge.id);
          removedKinds.add(srcMod === 'audio' ? '音频' : srcMod === 'video' ? '视频' : '图片');
        }
        continue;
      }

      if (nextIsVoiceClone) {
        if (srcMod === 'audio') {
          if (keptAudCount >= MAX_AUDIO_REFS_FOR_VOICE_CLONE) {
            toRemoveIds.push(edge.id);
            removedKinds.add('多余音频');
          } else {
            keptAudCount += 1;
          }
        } else if (srcMod === 'video' || srcMod === 'image') {
          toRemoveIds.push(edge.id);
          removedKinds.add(srcMod === 'video' ? '视频' : '图片');
        }
        continue;
      }

      if (nextIs15 && nextPurpose === 'dubbing') {
        if (srcMod === 'video') {
          if (keptVidCount >= 1) {
            toRemoveIds.push(edge.id);
            removedKinds.add('多余视频');
          } else {
            keptVidCount += 1;
          }
        } else if (srcMod === 'audio' || srcMod === 'image') {
          toRemoveIds.push(edge.id);
          removedKinds.add(srcMod === 'audio' ? '音频' : '图片');
        }
        continue;
      }

      if (nextIs15 && nextPurpose === 'separate') {
        if (srcMod === 'audio') {
          if (keptAudCount >= 1) {
            toRemoveIds.push(edge.id);
            removedKinds.add('多余音频');
          } else {
            keptAudCount += 1;
          }
        } else if (srcMod === 'video' || srcMod === 'image') {
          toRemoveIds.push(edge.id);
          removedKinds.add(srcMod === 'video' ? '视频' : '图片');
        }
        continue;
      }

      if (!nextIs15) {
        if (srcMod === 'video') {
          toRemoveIds.push(edge.id);
          removedKinds.add('视频');
        } else if (nextPurpose === 'voice') {
          if (srcMod === 'image') {
            toRemoveIds.push(edge.id);
            removedKinds.add('图片');
          } else if (srcMod === 'audio') {
            if (keptAudCount >= MAX_AUDIO_REFS_FOR_AUDIO_CLONE) {
              toRemoveIds.push(edge.id);
              removedKinds.add('多余音频');
            } else {
              keptAudCount += 1;
            }
          }
        } else if (srcMod === 'audio') {
          toRemoveIds.push(edge.id);
          removedKinds.add('音频');
        }
      }
    }

    if (toRemoveIds.length === 0) return;
    for (const edgeId of toRemoveIds) {
      state.removeEdge(edgeId);
    }
    const kindDesc = Array.from(removedKinds).join('/');
    const toastMsg =
      reasonKind === 'model'
        ? `已切换至 ${targetLabel}，并自动断开不兼容的${kindDesc}参考连线`
        : `已切换至「${targetLabel}」模式，并自动断开不兼容的${kindDesc}参考连线`;
    showToast(toastMsg, 'info');
  };

  const syncAudioParams = (
    patch: Partial<{
      purpose: AudioPurpose;
      voice_id: string;
      voice_clone_id: string | null;
      voice_reference_audio_url: string | null;
      speaker_id: string | null;
      format: AudioFormat;
      speed_ratio: number;
      pitch: number;
      volume_ratio: number;
      subtitles: boolean;
      target_language: string;
      dialogue_enhancement: AudioDialogueEnhancement;
      include_video: boolean;
      emotion: MinimaxSpeechEmotion;
      is_instrumental: boolean;
      lyrics: string;
    }>,
  ) => {
    updateNodeData(id, {
      params: buildCleanAudioParams({
        base: data.params ?? {},
        nextPurpose: patch.purpose,
        nextVoice: patch.voice_id,
        nextVoiceCloneId: patch.voice_clone_id,
        nextVoiceRefAudioUrl: patch.voice_reference_audio_url,
        nextSpeakerId: patch.speaker_id,
        nextFormat: patch.format,
        nextSpeed: patch.speed_ratio,
        nextPitch: patch.pitch,
        nextVolume: patch.volume_ratio,
        nextSubtitles: patch.subtitles,
        nextLang: patch.target_language,
        nextEnh: patch.dialogue_enhancement,
        nextIncludeVideo: patch.include_video,
        nextEmotion: patch.emotion,
        nextIsInstrumental: patch.is_instrumental,
        nextLyrics: patch.lyrics,
      }),
    });
  };

  const handleTogglePinColor = (c: Exclude<PinColor, null>) => {
    const next = pinColors.includes(c)
      ? pinColors.filter((x) => x !== c)
      : [...pinColors, c];
    updateNodeData(id, { pinColors: next });
  };

  const handleUploadAudioFile = async (file: File | undefined) => {
    if (!file || !canEditActiveCanvas || data.locked || lockedByAgent || isBusy) return;
    const check = validateMediaUploadFile(file);
    if (!check.ok || check.modality !== 'audio') {
      setComposerBanner({
        kind: 'error',
        text: check.error || '请上传常见音频格式 (MP3/WAV/OGG/M4A)',
      });
      return;
    }
    const originCanvasId = useCanvasStore.getState().activeCanvasId;
    try {
      setNodeRuntime(id, { status: 'generating', progress: 40, message: '上传音频中...' });
      const [uploaded, probedDuration] = await Promise.all([
        uploadAssetFile(file, resolveActiveCanvasUploadSpace()),
        probeLocalAudioDuration(file),
      ]);
      if (originCanvasId && useCanvasStore.getState().activeCanvasId !== originCanvasId) return;
      const latestNode = useCanvasStore.getState().nodes.find((n) => n.id === id);
      const curOutput =
        latestNode && latestNode.type === 'mediaNode' ? latestNode.data.output : data.output;
      const curVersions = curOutput?.versions ?? versions;
      const prevCount = curOutput?.versions_count ?? 0;
      const maxVer = Math.max(
        curOutput?.versions_max_version ?? 0,
        prevCount,
        curOutput?.active_version ?? 0,
        ...curVersions.map((v) => v.version ?? 0),
        curVersions.length,
      );
      const nextVer = maxVer + 1;
      const hasPriorGeneratedVersions =
        prevCount > curVersions.length ||
        curVersions.some(
          (v) =>
            !(
              v.prompt &&
              /^(本地上传|拖入上传|粘贴上传|上传素材)\s*[:：]/.test(v.prompt)
            ),
        );
      const mergedDuration =
        probedDuration ??
        (typeof uploaded.duration === 'number' &&
        Number.isFinite(uploaded.duration) &&
        uploaded.duration > 0
          ? uploaded.duration
          : undefined);
      const uploadedPatch = buildUploadedNodeOutput(
        {
          ...uploaded,
          ...(mergedDuration !== undefined ? { duration: mergedDuration } : {}),
        },
        {
          file,
          mimeType: file.type || uploaded.mime_type || 'audio/mpeg',
          prompt: `本地上传: ${file.name}`,
        },
      );
      const firstVer = uploadedPatch.versions[0];
      const newVerItem = {
        ...firstVer,
        version: nextVer,
      };
      const nextOutput: Record<string, unknown> = {
        ...(curOutput ?? {}),
        ...uploadedPatch,
        active_version: nextVer,
        active_version_id: null,
        versions: [...curVersions, newVerItem],
        versions_count: Math.max(prevCount, curVersions.length) + 1,
        versions_max_version: nextVer,
      };
      if (uploadedPatch.duration === undefined) {
        delete nextOutput.duration;
      }
      updateNodeData(id, {
        title:
          data.title && data.title !== 'Audio' && data.title !== '音频'
            ? data.title
            : file.name.slice(0, 32),
        ...(!hasPriorGeneratedVersions ? { model: undefined } : {}),
        params: {
          ...(data.params ?? {}),
          is_uploaded: true,
          source: 'upload',
        },
        output: nextOutput as LumenMediaNode['data']['output'],
      });
      setNodeRuntime(id, { status: 'done', progress: 100, message: '' });
    } catch (err) {
      if (originCanvasId && useCanvasStore.getState().activeCanvasId !== originCanvasId) return;
      setNodeRuntime(id, {
        status: 'failed',
        progress: 0,
        message: err instanceof Error ? err.message : '上传失败',
      });
    }
  };

  const handleDropFileOnNode = async (e: DragEvent<HTMLDivElement>) => {
    setIsDragOver(false);
    if (!canEditActiveCanvas || data.locked || lockedByAgent || isBusy) return;
    const file = e.dataTransfer.files?.[0];
    if (!file) return;
    const check = validateMediaUploadFile(file);
    if (check.modality !== 'audio') return;
    e.preventDefault();
    e.stopPropagation();
    await handleUploadAudioFile(file);
  };

  const handleSaveAsset = async () => {
    setCtxMenuPos(null);
    try {
      await saveNodeToAssetsApi(id);
      useRuntimeStore.getState().bumpLibraryRefresh('assets');
      setSavedFlag(true);
      window.setTimeout(() => setSavedFlag(false), 1800);
      showToast('已保存到素材库', 'success');
      setComposerBanner({ kind: 'delivered', agentText: '已保存到素材库 (按 L 可随时复用)' });
    } catch (err) {
      const msg = err instanceof Error ? err.message : '保存失败';
      showToast(msg, 'warning');
      setComposerBanner({
        kind: 'error',
        text: msg,
      });
    }
  };

  const handleDownload = () => {
    setCtxMenuPos(null);
    if (!audioUrl) return;
    const ext = resolveAudioFormatExt(audioUrl, data.output?.mime_type, audioFormat);
    const baseName = `${data.title || 'audio'}_v${activeVersion || 1}`.replace(
      /[\\/:*?"<>|]+/g,
      '_',
    );
    const filename = baseName.toLowerCase().endsWith(`.${ext}`) ? baseName : `${baseName}.${ext}`;
    void downloadMediaFile(audioUrl, filename, {
      assetId: data.output?.asset_id,
      nodeId: id,
    }).catch((err) => {
      showToast(err instanceof Error ? err.message : '下载音频失败', 'warning');
    });
  };

  const handleRunGenerate = async (runOpts?: { confirmOverwrite?: boolean }) => {
    if (!canEditActiveCanvas || data.locked || lockedByAgent || isBusy) return;
    stopDictation({ discardPending: true });

    const curStatus = useRuntimeStore.getState().providerStatus;
    if (curStatus.loaded && !isNodeModelProviderConfigured('audio', selectedModel, curStatus)) {
      showToast(getMissingProviderHintForNodeModel('audio', selectedModel), 'info');
      openSettingsModal(true, 'providers');
      return;
    }

    const { edges, nodes } = useCanvasStore.getState();
    const nodeById = new Map(nodes.map((n) => [n.id, n]));
    let liveHasVideoRef = false;
    let liveHasAudioRef = false;
    let liveHasImageRef = false;
    let liveUpstreamAudio: { assetId?: string; url: string } | null = null;
    for (const edge of edges) {
      if (edge.target !== id || isDerivedEdge(edge)) continue;
      const src = nodeById.get(edge.source);
      if (src && src.type === 'mediaNode') {
        if (src.data.modality === 'video') liveHasVideoRef = true;
        else if (src.data.modality === 'audio') {
          liveHasAudioRef = true;
          if (!liveUpstreamAudio) {
            liveUpstreamAudio = {
              assetId: src.data.output?.asset_id,
              url: src.data.output?.url || '',
            };
          }
        } else if (src.data.modality === 'image') liveHasImageRef = true;
      }
    }

    if (isDubbingMode && !liveHasVideoRef) {
      showToast('视频翻配模式需先连接 1 个视频节点', 'warning');
      return;
    }
    if (isSeparateMode && !liveHasAudioRef) {
      showToast('音频分轨模式需先连接 1 个音频节点', 'warning');
      return;
    }

    const rawPromptToRun = isDubbingMode ? '' : localPrompt.trim() || (data.prompt ?? '').trim();
    const lyricsToRun =
      isMiniMaxMusic && !isInstrumental
        ? localLyricsRef.current.trim() ||
          (typeof data.params?.lyrics === 'string' ? data.params.lyrics.trim() : '')
        : '';
    if (!isDubbingMode && !isSeparateMode) {
      if (isMiniMaxMusic) {
        if (!rawPromptToRun && !lyricsToRun && !isInstrumental) return;
      } else if (!rawPromptToRun) {
        return;
      }
    }
    const promptToRun = rawPromptToRun;

    if (isVolcIcl && liveHasAudioRef && !runOpts?.confirmOverwrite) {
      let clonesPool = voiceClones;
      try {
        clonesPool = await fetchVoiceClonesShared(true);
        voiceClonesLoadedRef.current = true;
        setVoiceClones(clonesPool);
      } catch {
        // Proceed with currently loaded clones if list fetch fails
      }
      const matchedActiveClone = voiceCloneId
        ? clonesPool.find((vc) => vc.id === voiceCloneId) ?? null
        : null;
      const targetSlot =
        speakerSlotId.trim() ||
        (matchedActiveClone?.provider === 'volcengine'
          ? matchedActiveClone.vendor_voice_id?.trim() || ''
          : '') ||
        (useRuntimeStore.getState().providerStatus.volcengineIclSpeakerId?.trim() ?? '');
      if (targetSlot) {
        const occupied = clonesPool.find(
          (vc) =>
            vc.status === 'ready' &&
            vc.provider === 'volcengine' &&
            vc.vendor_voice_id?.trim() === targetSlot,
        );
        const isSameAudioCache =
          occupied &&
          liveUpstreamAudio &&
          ((liveUpstreamAudio.assetId && occupied.source_asset_id === liveUpstreamAudio.assetId) ||
            (liveUpstreamAudio.url && occupied.source_audio_url === liveUpstreamAudio.url));
        if (occupied && !isSameAudioCache) {
          const maxTrainCount =
            typeof occupied.max_train_count === 'number' && occupied.max_train_count > 0
              ? occupied.max_train_count
              : 10;
          const trainCount =
            typeof occupied.train_count === 'number' && occupied.train_count >= 0
              ? occupied.train_count
              : 1;
          setIclOverwritePending({
            slotId: targetSlot,
            existingName: occupied.name || '已训练音色',
            trainCount,
            maxTrainCount,
            remainingCount: Math.max(0, maxTrainCount - trainCount),
          });
          return;
        }
      }
    }

    setIclOverwritePending(null);
    lyricsDirtyRef.current = false;
    const cleanParams = buildCleanAudioParams({
      base: data.params ?? {},
      nextLyrics: localLyricsRef.current,
      nextIsInstrumental: isInstrumental,
      nextEmotion: emotion,
      isRun: true,
      liveHasVideoRef,
      liveHasImageRef,
    });
    const execParams: Record<string, unknown> = runOpts?.confirmOverwrite
      ? { ...cleanParams, confirm_overwrite: true }
      : cleanParams;
    setNodeRuntime(id, {
      status: 'generating',
      progress: 15,
      message: t.canvas.directGenerating,
    });
    try {
      promptDirtyRef.current = false;
      await updateNodeData(id, {
        executionMode: 'manual',
        prompt: promptToRun,
        model: selectedModel,
        params: cleanParams,
      });
      await executeNodeDirect(id, promptToRun, selectedModel, execParams);
    } catch (err) {
      const msg = err instanceof Error ? err.message : '生成失败';
      setNodeRuntime(id, {
        status: 'failed',
        progress: 0,
        message: msg,
      });
      setComposerBanner({ kind: 'error', text: msg });
    }
  };

  const ctxMenuPortal = ctxMenuPos ? (
    <NodeContextMenuPortal
      nodeId={id}
      ctxMenuRef={ctxMenuRef}
      ctxMenuPos={ctxMenuPos}
      onClose={() => setCtxMenuPos(null)}
      hasContent={hasAudio}
      locked={data.locked}
      lockedByAgent={lockedByAgent}
      onSaveAsset={() => void handleSaveAsset()}
      maxBottomReserve={hasAudio ? 420 : 240}
      customContentActions={
        canEditActiveCanvas ? (
          <>
            <button
              type="button"
              disabled={lockedByAgent}
              onClick={() => {
                setCtxMenuPos(null);
                useRuntimeStore.getState().openAudioStudio(id, 'trim');
              }}
              className="flex w-full items-center gap-2.5 rounded-[8px] px-3 py-2 text-left font-medium transition-colors duration-100 hover:bg-control disabled:opacity-40 cursor-pointer"
            >
              <Scissors className="h-4 w-4 shrink-0 text-fg-muted" strokeWidth={1.75} />
              <span>音频剪辑与淡入淡出</span>
            </button>
            <button
              type="button"
              onClick={() => {
                setCtxMenuPos(null);
                useRuntimeStore.getState().openAudioStudio(id, 'subtitles');
              }}
              className="flex w-full items-center gap-2.5 rounded-[8px] px-3 py-2 text-left font-medium transition-colors duration-100 hover:bg-control cursor-pointer"
            >
              <Captions className="h-4 w-4 shrink-0 text-fg-muted" strokeWidth={1.75} />
              <span>提取 SRT 字幕节点</span>
            </button>
          </>
        ) : undefined
      }
    />
  ) : null;

  const shouldRenderLowDetail =
    isLowDetail &&
    !toolbarPresence.mounted &&
    !bottomComposerPresence.mounted &&
    !leftBranchOpen &&
    !rightBranchOpen;

  // Canvas-6: Resolve voice-clone reference audio (NEVER synthesized TTS data.output.url!) & character binding
  // Hoisted above `shouldRenderLowDetail` early return so hook count stays invariant across zoom LOD transitions.
  const paramVoiceCloneId = String(data.params?.voice_clone_id ?? '').trim();
  const effectiveBindVoiceCloneId =
    outputVoiceCloneId ||
    voiceCloneId ||
    paramVoiceCloneId ||
    matchedCachedCloneForRef?.id ||
    activeCloneRecord?.id ||
    '';
  const isVoiceCloneEligibleCard =
    hasAudio &&
    !isSeparateMode &&
    !isDubbingMode &&
    !isUploadedAudio &&
    (isVoiceClone ||
      Boolean(outputVoiceCloneId) ||
      Boolean(paramVoiceCloneId) ||
      (upstreamAudioRefCount === 1 && (purpose === 'voice' || isAudio15)));

  const paramRefAudioUrl =
    typeof data.params?.voice_reference_audio_url === 'string'
      ? data.params.voice_reference_audio_url.trim()
      : '';
  const originalRefAudioUrl = useMemo(() => {
    if (!isVoiceCloneEligibleCard) return '';
    const candidates = [
      upstreamAudioInfo?.url,
      activeCloneRecord?.source_audio_url,
      matchedCachedCloneForRef?.source_audio_url,
      paramRefAudioUrl,
    ];
    for (const raw of candidates) {
      const u = typeof raw === 'string' ? raw.trim() : '';
      if (u && u !== audioUrl) return u;
    }
    return '';
  }, [
    isVoiceCloneEligibleCard,
    upstreamAudioInfo?.url,
    activeCloneRecord?.source_audio_url,
    matchedCachedCloneForRef?.source_audio_url,
    paramRefAudioUrl,
    audioUrl,
  ]);

  const originalRefDuration =
    upstreamAudioInfo?.duration ??
    (typeof activeCloneRecord?.source_duration_sec === 'number' &&
    activeCloneRecord.source_duration_sec > 0
      ? activeCloneRecord.source_duration_sec
      : undefined) ??
    (typeof matchedCachedCloneForRef?.source_duration_sec === 'number' &&
    matchedCachedCloneForRef.source_duration_sec > 0
      ? matchedCachedCloneForRef.source_duration_sec
      : undefined) ??
    0;

  const [auditionTrack, setAuditionTrack] = useState<'cloned' | 'original'>(() => {
    const st = useAudioPlaybackStore.getState();
    return st.activeNodeId === id &&
      Boolean(originalRefAudioUrl) &&
      st.activeUrl === originalRefAudioUrl
      ? 'original'
      : 'cloned';
  });

  // Reset A/B audition back to cloned whenever synthesized audio URL changes
  const prevAudioUrlRef = useRef(audioUrl);
  useEffect(() => {
    if (prevAudioUrlRef.current !== audioUrl) {
      prevAudioUrlRef.current = audioUrl;
      setAuditionTrack('cloned');
      const st = useAudioPlaybackStore.getState();
      if (st.activeNodeId === id && st.activeUrl !== audioUrl) {
        st.stopIfNode(id);
      }
    }
  }, [audioUrl, id]);

  // Keep A/B audition coherent across remount/hydration & stop stale playback if reference audio changes/disconnects
  const prevOriginalRefUrlRef = useRef(originalRefAudioUrl);
  useEffect(() => {
    const prevRefUrl = prevOriginalRefUrlRef.current;
    if (prevRefUrl !== originalRefAudioUrl) {
      prevOriginalRefUrlRef.current = originalRefAudioUrl;
      const st = useAudioPlaybackStore.getState();
      if (
        !prevRefUrl &&
        originalRefAudioUrl &&
        st.activeNodeId === id &&
        st.activeUrl === originalRefAudioUrl
      ) {
        setAuditionTrack('original');
        return;
      }
      if (
        auditionTrack === 'original' ||
        (st.activeNodeId === id && Boolean(prevRefUrl) && st.activeUrl === prevRefUrl)
      ) {
        st.stopIfNode(id);
      }
      if (!originalRefAudioUrl) {
        setAuditionTrack('cloned');
      }
    } else if (auditionTrack === 'original' && !originalRefAudioUrl) {
      setAuditionTrack('cloned');
    }
  }, [auditionTrack, originalRefAudioUrl, id]);

  const effectiveCanvasLocked =
    !canEditActiveCanvas || canvasInteractiveLocked || Boolean(data.locked) || lockedByAgent;
  const showInteractiveControls = !isLowDetail && !shouldRenderLowDetail;
  const canAuditionAb = isVoiceCloneEligibleCard && Boolean(originalRefAudioUrl);
  const canBindVoiceToCharacter =
    isVoiceCloneEligibleCard &&
    !effectiveCanvasLocked &&
    Boolean(effectiveBindVoiceCloneId || originalRefAudioUrl) &&
    activeCharacterCards.length > 0;

  useEffect(() => {
    if (!bindCharMenuOpen) return;
    if (
      effectiveCanvasLocked ||
      !showInteractiveControls ||
      !canBindVoiceToCharacter ||
      dragging
    ) {
      setBindCharMenuOpen(false);
    }
  }, [
    bindCharMenuOpen,
    effectiveCanvasLocked,
    showInteractiveControls,
    canBindVoiceToCharacter,
    dragging,
  ]);

  useLayoutEffect(() => {
    if (!bindCharMenuOpen) {
      setBindCharMenuPos(null);
      return;
    }
    const updatePos = () => {
      const btn = bindCharBtnRef.current;
      if (!btn || !btn.isConnected) {
        setBindCharMenuOpen(false);
        return;
      }
      const rect = btn.getBoundingClientRect();
      const vw = window.innerWidth;
      const vh = window.innerHeight;
      if (
        (rect.width <= 0 && rect.height <= 0) ||
        rect.bottom < 0 ||
        rect.top > vh ||
        rect.right < 0 ||
        rect.left > vw
      ) {
        setBindCharMenuOpen(false);
        return;
      }
      const menuRect = bindCharMenuRef.current?.getBoundingClientRect();
      const estW = menuRect?.width || 224;
      const estH = Math.min(menuRect?.height || 200, 224);
      const left = Math.max(8, Math.min(rect.right - estW, vw - estW - 8));
      const fitsBelow = rect.bottom + 6 + estH <= vh - 8;
      const top = fitsBelow ? rect.bottom + 6 : Math.max(8, rect.top - estH - 6);
      const roundedTop = Math.round(top);
      const roundedLeft = Math.round(left);
      setBindCharMenuPos((prev) =>
        prev && prev.top === roundedTop && prev.left === roundedLeft
          ? prev
          : { top: roundedTop, left: roundedLeft },
      );
    };
    const onScroll = (e: Event) => {
      if (e.target instanceof Node && bindCharMenuRef.current?.contains(e.target)) {
        return;
      }
      updatePos();
    };
    const onWheel = (e: WheelEvent) => {
      if (e.target instanceof Node && bindCharMenuRef.current?.contains(e.target)) {
        return;
      }
      setBindCharMenuOpen(false);
    };
    updatePos();
    const raf = window.requestAnimationFrame(updatePos);
    const initialTransform = rfStore.getState().transform;
    const unsubViewport = rfStore.subscribe((state) => {
      const [tx, ty, tz] = state.transform;
      if (
        Math.abs(tx - initialTransform[0]) > 0.5 ||
        Math.abs(ty - initialTransform[1]) > 0.5 ||
        Math.abs(tz - initialTransform[2]) > 0.001
      ) {
        setBindCharMenuOpen(false);
      }
    });
    window.addEventListener('resize', updatePos);
    window.addEventListener('scroll', onScroll, true);
    window.addEventListener('wheel', onWheel, { capture: true, passive: true });
    return () => {
      window.cancelAnimationFrame(raf);
      unsubViewport();
      window.removeEventListener('resize', updatePos);
      window.removeEventListener('scroll', onScroll, true);
      window.removeEventListener('wheel', onWheel, true);
    };
  }, [bindCharMenuOpen, activeCharacterCards.length, rfStore]);

  // Low-zoom LOD card (hoisted audio playback continues uninterrupted!)
  // Color-coded semantic LOD: voice (indigo/blue), music (amber/orange), sfx (emerald)
  if (shouldRenderLowDetail) {
    const lodTheme =
      displayAudioPurpose === 'music'
        ? {
            bandCls:
              'bg-amber-500/20 border-b border-amber-500/35 text-amber-700 dark:text-amber-300',
            borderCls: 'border-amber-500/40',
            barCls: 'bg-amber-500/80 dark:bg-amber-400/85',
            badgeLabel: '配乐 BGM',
            BadgeIcon: Music,
          }
        : displayAudioPurpose === 'sfx'
          ? {
              bandCls:
                'bg-emerald-500/20 border-b border-emerald-500/35 text-emerald-700 dark:text-emerald-300',
              borderCls: 'border-emerald-500/40',
              barCls: 'bg-emerald-500/80 dark:bg-emerald-400/85',
              badgeLabel: '音效 SFX',
              BadgeIcon: Volume2,
            }
          : {
              bandCls:
                'bg-indigo-500/20 border-b border-indigo-500/35 text-indigo-700 dark:text-indigo-300',
              borderCls: 'border-indigo-500/40',
              barCls: 'bg-indigo-500/80 dark:bg-indigo-400/85',
              badgeLabel:
                displayAudioPurpose === 'dubbing'
                  ? '视频翻配'
                  : displayAudioPurpose === 'separate'
                    ? '智能分轨'
                    : '配音人声',
              BadgeIcon: Mic,
            };
    const LodPurposeIcon = lodTheme.BadgeIcon;
    const lodDurSec = Number(data.output?.duration ?? 0) || 0;
    return (
      <div
        ref={nodeRootRef}
        style={{ width: AUDIO_CARD_WIDTH, height: AUDIO_CARD_HEIGHT }}
        onContextMenu={(e) => {
          e.preventDefault();
          e.stopPropagation();
          if (refPick.active) return;
          setCtxMenuPos({ x: e.clientX, y: e.clientY });
        }}
        className={`lumen-node-card relative flex flex-col justify-between overflow-hidden rounded-[12px] border bg-panel shadow-lm-sm ${lodTheme.borderCls} ${
          refPick.isIneligible ? 'opacity-30 grayscale-[35%]' : ''
        }`}
      >
        <NodeFlowHandles />
        <NodeLowDetailHeader
          Icon={LodPurposeIcon}
          modality="audio"
          title={data.title}
          defaultTitle="Audio"
        />

        {/* Color-coded top header band */}
        <div
          className={`flex w-full items-center justify-between gap-2 px-3.5 py-2 ${lodTheme.bandCls}`}
        >
          <span className="inline-flex items-center gap-1.5 text-[12.5px] font-bold tracking-wide">
            <LodPurposeIcon className="h-4 w-4 shrink-0" strokeWidth={2.2} />
            <span>{lodTheme.badgeLabel}</span>
          </span>
          {lodDurSec > 0 && (
            <span className="font-mono text-[12px] font-bold tabular-nums opacity-90">
              {formatAudioTime(lodDurSec)}
            </span>
          )}
        </div>

        {/* Bold readable title */}
        <div className="w-full px-3.5 pt-1.5 text-left">
          <div className="truncate text-[15px] font-bold leading-snug text-fg">
            {data.title || 'Audio'}
          </div>
        </div>

        {/* High-contrast decorative waveform bars */}
        <div className="flex h-12 w-full items-end justify-between gap-1.5 px-3.5 pb-3">
          {WAVEFORM_BAR_HEIGHTS.slice(0, 18).map((barH, i) => (
            <span
              key={i}
              style={{ height: `${Math.max(24, barH)}%` }}
              className={`flex-1 rounded-full ${
                hasAudio ? lodTheme.barCls : 'bg-fg-faint/35'
              }`}
            />
          ))}
        </div>

        <NodeRefPickOverlay state={refPick} />
        {ctxMenuPortal}
      </div>
    );
  }

  const metaDuration = Number(data.output?.duration ?? 0) || 0;
  const displayAudioFormatLabel = resolveAudioFormatExt(
    audioUrl,
    data.output?.mime_type,
    audioFormat,
  ).toUpperCase();

  const handleSelectAuditionTrack = (
    e: ReactMouseEvent<HTMLButtonElement>,
    track: 'cloned' | 'original',
  ) => {
    e.stopPropagation();
    const targetUrl = track === 'original' && originalRefAudioUrl ? originalRefAudioUrl : audioUrl;
    const targetDur = track === 'original' && originalRefAudioUrl ? originalRefDuration : metaDuration;
    setAuditionTrack(track);
    if (!targetUrl) return;
    const st = useAudioPlaybackStore.getState();
    if (st.activeNodeId === id && st.activeUrl === targetUrl && st.isPlaying) {
      st.toggle(id, targetUrl, targetDur);
    } else {
      st.play(id, targetUrl, targetDur);
    }
  };

  const handleBindVoiceToCharacterCard = async (card: CharacterCardItem) => {
    if (!canEditActiveCanvas || bindingCharId) return;
    const boundClone = effectiveBindVoiceCloneId
      ? (voiceClones.find((vc) => vc.id === effectiveBindVoiceCloneId) ??
        activeCloneRecord ??
        matchedCachedCloneForRef)
      : null;
    // STRICT GUARD: voice_reference_audio_url MUST come from voiceClones.source_audio_url or incoming ref audio node, NEVER synthesized TTS data.output.url!
    const safeRefAudioUrl = [
      boundClone?.source_audio_url,
      activeCloneRecord?.source_audio_url,
      matchedCachedCloneForRef?.source_audio_url,
      upstreamAudioInfo?.url,
      paramRefAudioUrl,
    ]
      .map((u) => (typeof u === 'string' ? u.trim() : ''))
      .find((u) => Boolean(u) && u !== audioUrl);

    if (!effectiveBindVoiceCloneId && !safeRefAudioUrl) {
      showToast('未能解析复刻音色 ID 或原始参考音频', 'warning');
      return;
    }

    const resolvedVoiceModelSpec = effectiveBindVoiceCloneId
      ? boundClone?.model_spec ||
        (boundClone?.target_model
          ? resolveCanonicalNodeModel('audio', boundClone.target_model)
          : null) ||
        (isVoiceClone ? selectedModel : (card.voice_model_spec ?? null))
      : isVoiceClone
        ? selectedModel
        : (card.voice_model_spec ?? null);

    const cs = useCanvasStore.getState();
    const nowIso = new Date().toISOString();
    const patchedCard: CharacterCardItem = {
      ...card,
      voice_id: effectiveBindVoiceCloneId ? null : (card.voice_id ?? null),
      voice_clone_id: effectiveBindVoiceCloneId || null,
      voice_model_spec: resolvedVoiceModelSpec,
      voice_reference_audio_url: safeRefAudioUrl || card.voice_reference_audio_url || null,
      updated_at: nowIso,
    };

    const matchCard = (c: CharacterCardItem) =>
      (c.id && card.id && c.id === card.id) ||
      c.name.trim().toLowerCase() === card.name.trim().toLowerCase();

    setBindingCharId(card.id || card.name);
    try {
      if (cs.canvasCharacterCards.some(matchCard)) {
        const nextCanvasCards = cs.canvasCharacterCards.map((c) =>
          matchCard(c) ? patchedCard : c,
        );
        await cs.saveCanvasCharacterCards(nextCanvasCards, cs.activeCanvasId);
      } else if (
        cs.activeFolderId &&
        cs.activeFolderCanEdit &&
        cs.folderCharacterCards.some(matchCard)
      ) {
        const nextFolderCards = cs.folderCharacterCards.map((c) =>
          matchCard(c) ? patchedCard : c,
        );
        await cs.saveFolderCharacterCards(cs.activeFolderId, nextFolderCards);
      } else if (cs.activeCanvasId) {
        await cs.saveCanvasCharacterCards(
          [...cs.canvasCharacterCards, patchedCard],
          cs.activeCanvasId,
        );
      }
      setBindCharMenuOpen(false);
      showToast(`已将复刻音色绑定至 @${card.name}`, 'success');
    } catch (err) {
      showToast(err instanceof Error ? err.message : '绑定角色音色失败', 'warning');
    } finally {
      setBindingCharId(null);
    }
  };

  const activeScrubberUrl =
    auditionTrack === 'original' && originalRefAudioUrl ? originalRefAudioUrl : audioUrl;
  const activeScrubberDuration =
    auditionTrack === 'original' && originalRefAudioUrl ? originalRefDuration : metaDuration;
  const hasVoiceCloneCardRow = canAuditionAb || canBindVoiceToCharacter;

  return (
    <div
      ref={nodeRootRef}
      onClick={() => {
        if (ctxMenuPos) setCtxMenuPos(null);
      }}
      className="group relative flex flex-col"
    >
      <input
        ref={fileUploadInputRef}
        type="file"
        accept="audio/*"
        className="hidden"
        onChange={(e) => {
          const f = e.target.files?.[0];
          e.target.value = '';
          void handleUploadAudioFile(f);
        }}
      />

      {/* Top Action Bar (conditionally mounted with explicit isVisible) */}
      {toolbarPresence.mounted && !dragging && (
        <NodeToolbar
          isVisible
          position={Position.Top}
          align="center"
          offset={34}
          style={{ zIndex: 1020 }}
          className="lumen-node-hover-ui nodrag nopan"
        >
        <div
          onPointerDown={(e) => e.stopPropagation()}
          onClick={(e) => e.stopPropagation()}
          className={`flex origin-bottom items-center gap-0.5 rounded-[10px] border border-line-strong bg-elevated/95 p-1 shadow-lm-md backdrop-blur-md transition-[opacity,translate,scale] ${
            toolbarPresence.active
              ? 'translate-y-0 scale-100 opacity-100 duration-180'
              : 'pointer-events-none translate-y-1 scale-[0.98] opacity-0 duration-120'
          }`}
        >
          {canEditActiveCanvas && (
            <>
              {!lockedByAgent && (
                <TopBarIconBtn
                  label="音频剪辑与淡入淡出"
                  onClick={() => useRuntimeStore.getState().openAudioStudio(id, 'trim')}
                >
                  <Scissors className="h-3.5 w-3.5" strokeWidth={1.75} />
                </TopBarIconBtn>
              )}
              <TopBarIconBtn
                label="提取 SRT 字幕节点"
                onClick={() => useRuntimeStore.getState().openAudioStudio(id, 'subtitles')}
              >
                <Captions className="h-3.5 w-3.5" strokeWidth={1.75} />
              </TopBarIconBtn>
              {canMutateNode && !isBusy && (
                <TopBarIconBtn
                  label="替换音频"
                  onClick={() => fileUploadInputRef.current?.click()}
                >
                  <Upload className="h-3.5 w-3.5" strokeWidth={1.75} />
                </TopBarIconBtn>
              )}

              <span className="mx-0.5 h-4 w-px bg-line" />

              {!lockedByAgent && (
                <>
                  <NodePinColorMenu
                    pinColors={pinColors}
                    pinMenuOpen={pinMenuOpen}
                    onToggleMenu={() => setPinMenuOpen((v) => !v)}
                    onToggleColor={handleTogglePinColor}
                    onClearColors={() => {
                      updateNodeData(id, { pinColors: [] });
                      setPinMenuOpen(false);
                    }}
                  />

                  <span className="mx-0.5 h-4 w-px bg-line" />
                </>
              )}
            </>
          )}

          <NodeToolbarCommonActions
            savedFlag={savedFlag}
            onSaveAsset={() => void handleSaveAsset()}
            onDownload={handleDownload}
            downloadLabel="下载音频"
            onFullscreen={() => openFullscreenNode(id, false)}
            fullscreenLabel="全屏播放"
          />
        </div>
      </NodeToolbar>
      )}

      {/* External Header Row Above Card */}
      <NodeHeaderBar
        nodeId={id}
        title={data.title}
        defaultTitle="Audio"
        Icon={Music}
        modality="audio"
        isSingleSelected={isSingleSelected}
        pinColors={pinColors}
        locked={data.locked}
        lockedByAgent={lockedByAgent}
        agentName={data.agentName}
        agentColor={data.agentColor}
        isWaitingApproval={isWaitingApproval}
        isBusy={isBusy}
        gracefulLanding={runtime?.gracefulLanding}
        progress={progress}
        status={status}
        versions={versions}
        versionsCount={versionsCount}
        versionsTrimmed={versionsTrimmed}
        activeVersion={activeVersion}
        versionMenuOpen={versionMenuOpen}
        setVersionMenuOpen={setVersionMenuOpen}
        versionMenuWidthClass="w-40"
        onContextMenu={(e) => {
          e.preventDefault();
          e.stopPropagation();
          if (refPick.active) return;
          setCtxMenuPos({ x: e.clientX, y: e.clientY });
        }}
        extraBadge={
          hasAudio && stemBadgeText ? (
            <span title={activeTrackDesc || stemTypeLabel} className="inline-flex max-w-[136px]">
              <Badge tone="accent" className="truncate">
                {stemBadgeText}
              </Badge>
            </span>
          ) : null
        }
        renderVersionContent={(v) => (
          <span className="truncate">
            v{v.version} · {(v.prompt || '音频').slice(0, 10)}
          </span>
        )}
      />

      {/* Left & Right Branching Menus */}
      <NodeBranchMenus
        nodeId={id}
        leftBranchOpen={leftBranchOpen}
        setLeftBranchOpen={setLeftBranchOpen}
        rightBranchOpen={rightBranchOpen}
        setRightBranchOpen={setRightBranchOpen}
        leftItems={activeAudioLeftItems}
        rightItems={AUDIO_RIGHT_GENERATE_ITEMS}
        hideLeftBranch={isUploadedAudio}
      />

      {/* Main Audio Card */}
      <div className="relative">
        <NodeSideBranchButtons
          nodeId={id}
          selected={selected}
          isSingleSelected={isSingleSelected}
          leftBranchOpen={leftBranchOpen}
          setLeftBranchOpen={setLeftBranchOpen}
          rightBranchOpen={rightBranchOpen}
          setRightBranchOpen={setRightBranchOpen}
          hideLeftBranch={
            isUploadedAudio || Boolean(data.locked) || lockedByAgent || status === 'generating'
          }
          leftTitle={
            isMiniMaxSpeech
              ? '接入台词文本 · 拖拽手动连线'
              : isMiniMaxMusic
                ? '接入曲风/歌词文本 · 拖拽手动连线'
                : isVoiceClone
                  ? '接入 3~20s 纯人声音频或台词文本 · 拖拽手动连线'
                  : isSeparateMode
                    ? '添加待分轨音频 · 拖拽手动连线'
                    : isDubbingMode
                      ? '添加待翻配视频 · 拖拽手动连线'
                      : isAudio15
                        ? '添加参考音视频/图片 · 拖拽手动连线'
                        : purpose === 'voice'
                          ? '点击接入台词/音色克隆 · 拖拽手动连线'
                          : '点击接入文本/看图配乐 · 拖拽手动连线'
          }
          rightTitle="点击衍生下游 · 拖拽手动连线"
        />

        <div
          style={{ width: AUDIO_CARD_WIDTH, height: AUDIO_CARD_HEIGHT }}
          onContextMenu={(e) => {
            e.preventDefault();
            e.stopPropagation();
            if (refPick.active) return;
            setCtxMenuPos({ x: e.clientX, y: e.clientY });
          }}
          onDragOver={(e) => {
            if (
              canEditActiveCanvas &&
              !data.locked &&
              !lockedByAgent &&
              !isBusy &&
              isEligibleAudioDrag(e.dataTransfer)
            ) {
              e.preventDefault();
              e.dataTransfer.dropEffect = 'copy';
              if (!isDragOver) setIsDragOver(true);
            } else if (isDragOver) {
              setIsDragOver(false);
            }
          }}
          onDragLeave={(e) => {
            if (!e.currentTarget.contains(e.relatedTarget as Node | null)) {
              setIsDragOver(false);
            }
          }}
          onDrop={(e) => void handleDropFileOnNode(e)}
          onDoubleClick={(e) => {
            if (refPick.active) return;
            e.stopPropagation();
            if (hasAudio) {
              openFullscreenNode(id, false);
            } else if (
              !isPlannedOrSkippedEmptyAudio &&
              canEditActiveCanvas &&
              !data.locked &&
              !lockedByAgent &&
              !isBusy
            ) {
              fileUploadInputRef.current?.click();
            }
          }}
          className={`lumen-node-card relative flex flex-col overflow-hidden rounded-[12px] border border-line bg-panel shadow-lm-sm transition-[border-color,background-color,opacity] duration-150 group-hover:border-line-strong ${
            isBusy ? 'lumen-gen-shimmer' : ''
          } ${isHighlighted ? '!border-accent' : ''} ${
            isDragOver && canEditActiveCanvas && !data.locked && !lockedByAgent && !isBusy
              ? 'ring-2 ring-accent !border-accent'
              : lockedByAgent
                ? 'ring-2 ring-warn/45'
                : ''
          } ${isFlashing ? 'lumen-agent-flash' : ''} ${
            refPick.isIneligible ? 'opacity-30 grayscale-[35%]' : ''
          }`}
        >
          {isBusy && (
            <div
              style={{ width: `${Math.max(8, progress)}%` }}
              className="lumen-brand-bar pointer-events-none absolute top-0 left-0 z-30 h-[2px] transition-[width] duration-300"
            />
          )}
          <NodeRefPickOverlay state={refPick} />
          <NodeWireDragOverlay nodeId={id} />
          {isWaitingApproval && <NodeCardWaitingOverlay hasContent={hasAudio} />}

          {hasAudio ? (
            <div className="flex h-full w-full flex-col justify-between p-3.5">
              {/* Top Header & Subtitle Transcript Preview */}
              <div className="min-w-0 space-y-1">
                <div className="flex items-center justify-between gap-2">
                  <span className="truncate text-[12px] font-medium text-fg">
                    {data.title || 'Audio'}
                  </span>
                  <span className="shrink-0 text-[11px] font-medium text-fg-faint">
                    {displayPurposeMeta.label} · {displayAudioFormatLabel}
                  </span>
                </div>
                {transcriptPreview ? (
                  <p
                    className={`${
                      hasVoiceCloneCardRow ? 'line-clamp-1' : 'line-clamp-2'
                    } text-[11px] leading-snug text-fg-muted`}
                  >
                    {transcriptPreview}
                  </p>
                ) : (
                  <p className="truncate text-[11px] text-fg-faint">
                    {isUploadedAudio ? '本地音频素材' : activeModelMeta.label}
                  </p>
                )}

                {hasVoiceCloneCardRow && (
                  <div className="nodrag flex items-center justify-between gap-1.5 pt-0.5">
                    {canAuditionAb ? (
                      <div
                        onPointerDown={(e) => e.stopPropagation()}
                        onClick={(e) => e.stopPropagation()}
                        className="inline-flex h-[22px] items-center rounded-[6px] border border-line bg-control/85 p-0.5 text-[10px] font-medium"
                      >
                        <button
                          type="button"
                          onClick={(e) => handleSelectAuditionTrack(e, 'cloned')}
                          title="播放本节点合成的复刻语音"
                          className={`inline-flex h-[18px] items-center rounded-[4px] px-1.5 transition-colors cursor-pointer ${
                            auditionTrack === 'cloned'
                              ? 'bg-panel font-semibold text-accent shadow-lm-xs'
                              : 'text-fg-muted hover:text-fg'
                          }`}
                        >
                          听复刻
                        </button>
                        <button
                          type="button"
                          onClick={(e) => handleSelectAuditionTrack(e, 'original')}
                          title={`对比试听原始参考人声${
                            upstreamAudioInfo?.title ? `（${upstreamAudioInfo.title}）` : ''
                          }`}
                          className={`inline-flex h-[18px] items-center rounded-[4px] px-1.5 transition-colors cursor-pointer ${
                            auditionTrack === 'original'
                              ? 'bg-panel font-semibold text-accent shadow-lm-xs'
                              : 'text-fg-muted hover:text-fg'
                          }`}
                        >
                          听原声
                        </button>
                      </div>
                    ) : (
                      <span />
                    )}

                    {canBindVoiceToCharacter && (
                      <button
                        ref={bindCharBtnRef}
                        type="button"
                        onPointerDown={(e) => e.stopPropagation()}
                        onClick={(e) => {
                          e.stopPropagation();
                          setBindCharMenuOpen((v) => !v);
                        }}
                        title="一键将当前复刻音色与参考人声绑定到 @角色卡"
                        className={`inline-flex h-[22px] items-center gap-1 rounded-[6px] border px-2 text-[10px] font-medium transition-colors cursor-pointer ${
                          bindCharMenuOpen
                            ? 'border-accent/45 bg-accent-soft text-accent'
                            : 'border-line bg-control/85 text-fg-muted hover:border-accent/40 hover:text-fg'
                        }`}
                      >
                        <UserRound className="h-2.5 w-2.5 shrink-0" strokeWidth={1.85} />
                        <span>绑定角色音色</span>
                      </button>
                    )}
                  </div>
                )}
              </div>

              <AudioPlaybackScrubber
                nodeId={id}
                audioUrl={activeScrubberUrl}
                metaDuration={activeScrubberDuration}
                isBusy={isBusy}
                gracefulLanding={Boolean(
                  (status === 'generating' || status === 'queued') && runtime?.gracefulLanding,
                )}
                gracefulLandingMessage={runtime?.message}
                progress={progress}
              />
            </div>
          ) : isPlannedOrSkippedEmptyAudio ? (
            <div className="flex h-full w-full flex-col items-center justify-center gap-2 px-4 py-2.5 text-center select-none">
              <span
                title={audioSkipReasonTip}
                className={`inline-flex items-center gap-1.5 rounded-full border px-2.5 py-0.5 text-[11px] font-medium ${
                  isAudioExplicitSkipped
                    ? 'border-warn/35 bg-warn/12 text-amber-800 dark:text-warn'
                    : 'border-accent/35 bg-accent-soft text-accent'
                }`}
              >
                <span
                  className={`h-1.5 w-1.5 shrink-0 rounded-full ${
                    isAudioExplicitSkipped ? 'bg-warn' : 'bg-accent'
                  }`}
                />
                <span>
                  {isAudioExplicitSkipped
                    ? `已跳过 · 待生成${displayPurposeMeta.label}`
                    : `待生成${displayPurposeMeta.label}`}
                </span>
              </span>

              <p
                title={plannedAudioPromptText}
                className="line-clamp-2 max-w-full text-[11.5px] leading-relaxed text-fg-muted"
              >
                {plannedAudioPromptText}
              </p>

              {canMutateNode && (
                <div
                  onPointerDown={(e) => e.stopPropagation()}
                  onClick={(e) => e.stopPropagation()}
                  className="nodrag flex items-center gap-2.5"
                >
                  <button
                    type="button"
                    onClick={() => void handleRunGenerate()}
                    className="lm-press inline-flex h-7 items-center gap-1.5 rounded-full bg-cta px-3.5 text-[12px] font-medium text-cta-fg shadow-lm-cta transition-colors hover:bg-cta-hover cursor-pointer"
                  >
                    <Sparkles className="h-3 w-3 shrink-0" strokeWidth={2} />
                    <span>立即生成</span>
                  </button>
                  <button
                    type="button"
                    onClick={() => fileUploadInputRef.current?.click()}
                    className="text-[11px] text-fg-faint transition-colors hover:text-fg-muted hover:underline cursor-pointer"
                  >
                    或上传音频
                  </button>
                </div>
              )}
            </div>
          ) : (
            <div className="flex h-full w-full flex-col items-center justify-center gap-2 px-4 text-center select-none">
              <span className="text-[12px] text-fg-faint">
                {canEditActiveCanvas ? '拖入或点击上传音频' : '暂无音频内容'}
              </span>

              {canEditActiveCanvas && !data.locked && !lockedByAgent && !isBusy && (
                <div
                  onPointerDown={(e) => e.stopPropagation()}
                  onClick={(e) => e.stopPropagation()}
                  className="nodrag"
                >
                  <NodeEmptyUploadPill onUploadClick={() => fileUploadInputRef.current?.click()} />
                </div>
              )}

              {isBusy &&
                ((status === 'generating' || status === 'queued') && runtime?.gracefulLanding ? (
                  <div
                    title={runtime?.message}
                    className="inline-flex max-w-full items-center gap-1.5 rounded-[6px] border border-warn/35 bg-elevated/95 px-2 py-0.5 text-[11px] font-medium text-amber-800 shadow-lm-sm dark:text-warn"
                  >
                    <span className="h-1.5 w-1.5 shrink-0 rounded-full bg-warn animate-pulse" />
                    <span className="truncate">收尾落盘中（已停后续）</span>
                  </div>
                ) : (
                  <div className="flex items-center gap-2 text-[11px] tabular-nums text-fg-muted">
                    <span className="max-w-[180px] truncate">
                      {runtime?.message || '正在合成音频...'}
                    </span>
                    <span className="shrink-0 font-medium text-accent">
                      {Math.max(8, progress)}%
                    </span>
                  </div>
                ))}
            </div>
          )}

          {status === 'failed' && !isBusy && (
            <NodeErrorBanner
              message={runtime?.message || data.output?.error || '生成失败'}
              canRetry={canMutateNode}
              onRetry={() => void handleRunGenerate()}
            />
          )}
        </div>
      </div>

      {bindCharMenuOpen &&
        bindCharMenuPos &&
        typeof document !== 'undefined' &&
        createPortal(
          <div
            ref={bindCharMenuRef}
            data-lumen-popover="bind-char"
            onPointerDown={(e) => e.stopPropagation()}
            onClick={(e) => e.stopPropagation()}
            style={{
              position: 'fixed',
              top: bindCharMenuPos.top,
              left: bindCharMenuPos.left,
              zIndex: LAYERS.CONTEXT_PORTAL,
            }}
            className="lumen-anim-popover nodrag nowheel w-[224px] max-h-56 overflow-y-auto rounded-[11px] border border-line-strong bg-elevated p-1.5 text-[12px] text-fg shadow-lm-lg"
          >
            <div className="px-2 py-1 text-[11px] font-semibold text-fg-muted">
              绑定复刻音色至 @角色卡
            </div>
            <div className="space-y-0.5">
              {activeCharacterCards.map((card) => {
                const isAlreadyBound = Boolean(
                  (effectiveBindVoiceCloneId &&
                    card.voice_clone_id === effectiveBindVoiceCloneId) ||
                    (!effectiveBindVoiceCloneId &&
                      originalRefAudioUrl &&
                      card.voice_reference_audio_url === originalRefAudioUrl &&
                      card.voice_model_spec === selectedModel),
                );
                const isSavingCard = bindingCharId === (card.id || card.name);
                const thumbUrl = card.avatar_url || card.reference_image_urls?.[0] || '';
                return (
                  <button
                    key={card.id || card.name}
                    type="button"
                    disabled={Boolean(bindingCharId)}
                    onClick={() => void handleBindVoiceToCharacterCard(card)}
                    className="flex w-full items-center justify-between gap-2 rounded-[8px] px-2 py-1.5 text-left transition-colors hover:bg-hover disabled:opacity-50 cursor-pointer"
                  >
                    <span className="flex min-w-0 items-center gap-2">
                      {thumbUrl ? (
                        <img
                          src={thumbUrl}
                          alt={card.name}
                          className="h-5 w-5 shrink-0 rounded-full border border-line object-cover"
                        />
                      ) : (
                        <span className="flex h-5 w-5 shrink-0 items-center justify-center rounded-full border border-line bg-control text-fg-muted">
                          <UserRound className="h-3 w-3" />
                        </span>
                      )}
                      <span className="truncate font-medium text-fg">@{card.name}</span>
                    </span>
                    {isSavingCard ? (
                      <Loader2 className="h-3.5 w-3.5 shrink-0 animate-spin text-accent" />
                    ) : isAlreadyBound ? (
                      <span className="inline-flex shrink-0 items-center gap-0.5 text-[10px] font-medium text-ok">
                        <Check className="h-3 w-3" />
                        <span>已绑定</span>
                      </span>
                    ) : null}
                  </button>
                );
              })}
            </div>
          </div>,
          document.body,
        )}

      {/* Bottom Parameter Console (conditionally mounted with explicit isVisible) */}
      {bottomComposerPresence.mounted && !dragging && (
        <NodeToolbar
          isVisible
          position={Position.Bottom}
          align="center"
          offset={14}
          style={{ zIndex: 1020 }}
          className="lumen-node-hover-ui nodrag nopan nowheel"
        >
        <div
          ref={bottomToolbarRef}
          style={
            toolbarLayout.offsetX !== 0 ||
            toolbarLayout.offsetY !== 0 ||
            toolbarLayout.isCompactZoom
              ? {
                  transform: `translate3d(${toolbarLayout.offsetX}px, ${toolbarLayout.offsetY}px, 0)${
                    toolbarLayout.isCompactZoom ? ' scale(0.88)' : ''
                  }`,
                  transformOrigin: 'top center',
                }
              : undefined
          }
          onPointerDown={(e) => e.stopPropagation()}
          onClick={(e) => e.stopPropagation()}
          className={`flex w-[min(520px,calc(var(--lumen-stage-w,100vw)-88px))] flex-col justify-between rounded-[12px] border border-line-strong bg-elevated ${
            toolbarLayout.isCompactZoom ? 'p-2.5' : 'p-3'
          } text-fg shadow-lm-lg transition-[opacity,translate] ${
            bottomComposerPresence.active
              ? 'translate-y-0 opacity-100 duration-180'
              : 'pointer-events-none -translate-y-1.5 opacity-0 duration-120'
          }`}
        >
          <div>
            <NodeUpstreamRefStrip
              upstreamRefs={upstreamRefs}
              emptyTextFallback="已连接的画布上下文"
              indexBadgeModalities={
                isAudio15 && !isSeparateMode && !isDubbingMode
                  ? AUDIO_SEED15_GENERATE_INDEX_BADGES
                  : NO_INDEX_BADGES
              }
              onAddRefClick={() => {
                setModelMenuOpen(false);
                setPurposeMenuOpen(false);
                setVoiceMenuOpen(false);
                setEmotionMenuOpen(false);
                setLangMenuOpen(false);
                setSettingsMenuOpen(false);
                startRefPickSession({
                  targetNodeId: id,
                  targetTitle: data.title || 'Audio',
                  allowedModalities: allowedAudioRefModalities,
                  initialSelectedIds: upstreamRefs
                    .filter((u) => allowedAudioRefModalities.includes(u.modality))
                    .map((u) => u.nodeId),
                  ...(isSeparateMode || isDubbingMode ? { maxSelect: 1 } : {}),
                });
              }}
              addButtonTitle={
                isMiniMaxSpeech
                  ? '在画布中选择台词文本节点'
                  : isMiniMaxMusic
                    ? '在画布中选择曲风或歌词文本节点'
                    : isVoiceClone
                      ? '在画布中选择 1 段 3~20s 纯人声音频（用于高保真声音复刻）或台词文本'
                      : isSeparateMode
                        ? '添加待分轨音频（在画布中选择 1 段音频）'
                        : isDubbingMode
                          ? '添加待翻配视频（在画布中选择 1 段视频）'
                          : isAudio15
                            ? '添加参考音视频/图片或台词文本'
                            : purpose === 'voice'
                              ? '在画布中选择台词文本或参考音频（零样本音色克隆）'
                              : '在画布中选择歌词/氛围文本或参考图片（看图配乐）'
              }
              countLabel={upstreamRefs.length > 0 ? `参考 ${upstreamRefs.length} 项` : null}
            />

            {/* Voice-Clone Reference Audio Info & Audition Banner */}
            {isVoiceClone && (
              upstreamAudioInfo ? (
                <div className="mb-2 flex items-center justify-between gap-2 rounded-[8px] border border-line bg-panel/85 px-2.5 py-1.5 text-[11px]">
                  <div className="flex min-w-0 items-center gap-2">
                    {upstreamAudioInfo.url && (
                      <button
                        type="button"
                        onClick={() =>
                          useAudioPlaybackStore
                            .getState()
                            .toggle(
                              `vc-ref:${upstreamAudioInfo.nodeId}`,
                              upstreamAudioInfo.url,
                              upstreamAudioInfo.duration,
                            )
                        }
                        title={
                          activeAuditionId === `vc-ref:${upstreamAudioInfo.nodeId}`
                            ? '暂停试听参考音频'
                            : '试听已连参考音频'
                        }
                        className="flex h-5 w-5 shrink-0 items-center justify-center rounded-[5px] bg-accent-soft text-accent transition-opacity hover:opacity-85 cursor-pointer"
                      >
                        {activeAuditionId === `vc-ref:${upstreamAudioInfo.nodeId}` ? (
                          <Pause className="h-3 w-3" />
                        ) : (
                          <Play className="h-3 w-3 fill-current" />
                        )}
                      </button>
                    )}
                    <span className="truncate font-medium text-fg" title={upstreamAudioInfo.title}>
                      参考音频：{upstreamAudioInfo.title}
                    </span>
                    {upstreamAudioInfo.duration !== undefined ? (
                      upstreamAudioInfo.duration < 3 ? (
                        <span className="shrink-0 rounded-[5px] bg-warn/14 px-1.5 py-0.5 text-[10px] font-medium text-warn tabular-nums">
                          {upstreamAudioInfo.duration.toFixed(1)}s · 偏短(&lt;3s)
                        </span>
                      ) : upstreamAudioInfo.duration > 20 ? (
                        <span className="shrink-0 rounded-[5px] bg-warn/14 px-1.5 py-0.5 text-[10px] font-medium text-warn tabular-nums">
                          {upstreamAudioInfo.duration.toFixed(1)}s · 将自动裁至 12~18s
                        </span>
                      ) : (
                        <span className="shrink-0 rounded-[5px] bg-ok/14 px-1.5 py-0.5 text-[10px] font-medium text-ok tabular-nums">
                          {upstreamAudioInfo.duration.toFixed(1)}s · 3~20s 最佳
                        </span>
                      )
                    ) : (
                      <span className="shrink-0 text-[10px] text-fg-faint">建议 3~20s 清晰人声</span>
                    )}
                  </div>
                  {matchedCachedCloneForRef ? (
                    <span className="shrink-0 rounded-[5px] border border-ok/30 bg-ok/10 px-1.5 py-0.5 text-[10px] font-medium text-ok">
                      命中缓存 · 免重训
                    </span>
                  ) : (
                    <span className="shrink-0 text-[10px] text-fg-faint">
                      {isVolcIcl ? 'ICL 2.0 参考' : '高保真参考'}
                    </span>
                  )}
                </div>
              ) : !voiceCloneId && !speakerSlotId && !(voiceId && (voiceId.startsWith('S_') || voiceId.startsWith('vcl_'))) ? (
                <div className="mb-2 rounded-[8px] border border-dashed border-line bg-panel/50 px-2.5 py-1.5 text-[11px] text-fg-faint">
                  {isVolcIcl
                    ? '请连入 3~20s 纯音频节点（视频请先「提取音轨」），或在下方选择「我的复刻音色」/ 填 S_... 槽位'
                    : '请连入 1 段 3~20s 清晰人声音频（视频请先「提取音轨」），或在下方选择「我的复刻音色」'}
                </div>
              ) : null
            )}

            {/* Inline Volcengine ICL 2.0 Slot Overwrite Confirmation */}
            {iclOverwritePending && (
              <div className="mb-2 space-y-1.5 rounded-[8px] border border-warn/50 bg-warn/12 px-2.5 py-2 text-[11px]">
                <div className="flex items-start gap-1.5 text-amber-900 dark:text-warn">
                  <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
                  <div className="leading-snug">
                    <span className="font-semibold">
                      确认覆写槽位 {iclOverwritePending.slotId}：
                    </span>
                    当前已绑定「{iclOverwritePending.existingName}」，已训练{' '}
                    {iclOverwritePending.trainCount}/{iclOverwritePending.maxTrainCount} 次（剩余{' '}
                    {iclOverwritePending.remainingCount} 次）。用新参考音频生成将消耗 1 次训练额度。
                  </div>
                </div>
                <div className="flex items-center justify-end gap-1.5">
                  <button
                    type="button"
                    disabled={isBusy}
                    onClick={() => setIclOverwritePending(null)}
                    className="h-6 rounded-[6px] border border-line bg-panel px-2 text-[11px] font-medium text-fg-muted hover:text-fg disabled:opacity-40 cursor-pointer"
                  >
                    取消
                  </button>
                  <button
                    type="button"
                    disabled={isBusy || iclOverwritePending.remainingCount <= 0}
                    onClick={() => void handleRunGenerate({ confirmOverwrite: true })}
                    className="h-6 rounded-[6px] bg-cta px-2.5 text-[11px] font-medium text-cta-fg hover:bg-cta-hover disabled:opacity-40 cursor-pointer"
                  >
                    确认覆写并生成
                  </button>
                </div>
              </div>
            )}

            <div className="relative mb-2 flex items-start gap-2">
              <textarea
                ref={promptInputRef}
                value={localPrompt}
                onChange={handlePromptChange}
                onClick={handlePromptClick}
                onKeyUp={handlePromptKeyUp}
                onFocus={() => setLocalEditingNodeId(id)}
                onBlur={() => {
                  if (useRuntimeStore.getState().localEditingNodeId === id) {
                    setLocalEditingNodeId(null);
                  }
                  promptDirtyRef.current = false;
                  if (localPrompt !== (data.prompt ?? '')) {
                    void updateNodeData(id, { prompt: localPrompt });
                  }
                }}
                onKeyDown={(e) => {
                  if (handleMentionKeyDown(e)) return;
                  if (e.key === 'Escape' && promptExpanded) {
                    e.preventDefault();
                    setPromptExpanded(false);
                    return;
                  }
                  if (e.key === 'Enter' && !e.shiftKey && !e.nativeEvent.isComposing) {
                    e.preventDefault();
                    void handleRunGenerate();
                  }
                }}
                rows={promptExpanded ? 10 : toolbarLayout.isCompactZoom ? 2 : 3}
                readOnly={isDubbingMode}
                placeholder={
                  isMiniMaxMusic
                    ? '描述曲风、流派、配器、节奏与情绪氛围（如：温暖治愈独立民谣，木吉他与大提琴，95 BPM）'
                    : isMiniMaxSpeech
                      ? '输入要朗读的配音台词，支持 <#0.5#> 停顿与 (laughs)/(sighs) 语气词，或 @ 引用角色音色'
                      : isVoiceClone
                        ? '输入要合成的新台词文本（将使用上方参考人声或已选「我的复刻音色」高保真朗读，无需附带额外说明）'
                        : isDubbingMode
                          ? '视频翻配无需填写提示词：连入左侧源视频后，在下方选择目标语种即可自动翻译并克隆原声配音'
                          : isSeparateMode
                            ? '用听觉特征描述分轨策略（如：分离清亮女声人声、分离钢琴弦乐配乐；留空默认拆分为人声/BGM/音效）'
                            : isAudio15
                              ? purpose === 'music'
                                ? '描述纯器乐配乐的乐器编配、情绪节奏与氛围（最长 6 分钟，不支持人声歌唱，如：温暖疗愈的原声吉他与大提琴铺底）'
                                : purpose === 'sfx'
                                  ? '描述纯环境与动作音效的材质、空间混响与动态变化（如：清晨林间微风拂过树叶，远处传来清脆鸟鸣与木屋推门声）'
                                  : hasUpstreamAudioRef
                                    ? '用双引号包裹台词并用 @音频1 绑定音色，如：旁白（@音频1）以温和语气说：“欢迎来到深空站。”'
                                    : hasUpstreamVideoRef
                                      ? '用双引号包裹需朗读的台词并描述画面配音/音效，如：女主低声说：“别回头。”伴随轻缓脚步声与风声'
                                      : '用双引号包裹台词并描述音色与氛围，如：温暖磁性男声旁白说：“故事从雨夜开始。”伴随细雨声'
                              : purpose === 'voice'
                                ? '输入配音台词，输入 @ 引用角色音色或参考音频'
                                : purpose === 'sfx'
                                  ? '描述动作材质与听感音效（如：老式木门缓慢推开的吱呀声，伴随轻微风声）'
                                  : '描述乐器编配、情绪节奏与音乐风格（如：温暖治愈的吉他与钢琴轻音乐）'
                }
                className={`w-full resize-none bg-transparent text-[13px] leading-relaxed text-fg placeholder:text-fg-faint outline-none ${
                  isDubbingMode ? 'cursor-default opacity-75' : ''
                } ${
                  promptExpanded
                    ? 'min-h-[160px] max-h-[min(300px,calc(var(--lumen-stage-h,100vh)-260px))] overflow-y-auto'
                    : ''
                }`}
              />

              <button
                type="button"
                onClick={() => setPromptExpanded((v) => !v)}
                title={promptExpanded ? '收起输入框' : '展开长文本/歌词编辑'}
                className="mt-0.5 flex h-6 w-6 shrink-0 items-center justify-center rounded-[6px] text-fg-faint transition-colors hover:bg-control hover:text-fg cursor-pointer"
              >
                {promptExpanded ? (
                  <Minimize2 className="h-3.5 w-3.5" strokeWidth={1.75} />
                ) : (
                  <Maximize2 className="h-3.5 w-3.5" strokeWidth={1.75} />
                )}
              </button>

              {!isDubbingMode && atMatch && mentionCandidates.length > 0 && (
                <div
                  data-lumen-popover="at-ref"
                  style={{ zIndex: LAYERS.INLINE_POPOVER }}
                  className="absolute bottom-full left-0 mb-1.5"
                >
                  <AtMentionMenu
                    candidates={mentionCandidates}
                    query={atMatch.query}
                    activeIndex={atActiveIdx}
                    onHoverIndex={setAtActiveIdx}
                    onSelect={insertMentionCandidate}
                    onDismiss={() => setAtMatch(null)}
                  />
                </div>
              )}
            </div>

            {isMiniMaxMusic && !isInstrumental && (
              <div className="mb-2 rounded-[8px] border border-line bg-panel/75 px-2.5 py-2">
                <div className="mb-1 flex items-center justify-between text-[11px]">
                  <span className="font-medium text-fg-muted">结构化歌词（可选）</span>
                  <span className="text-[10px] text-fg-faint">支持 [Verse] / [Chorus] / [Bridge]</span>
                </div>
                <textarea
                  ref={lyricsInputRef}
                  value={localLyrics}
                  onChange={(e) => setUserLyrics(e.target.value)}
                  onFocus={() => setLocalEditingNodeId(id)}
                  onBlur={() => {
                    if (useRuntimeStore.getState().localEditingNodeId === id) {
                      setLocalEditingNodeId(null);
                    }
                    lyricsDirtyRef.current = false;
                    const serverLyrics =
                      typeof data.params?.lyrics === 'string' ? data.params.lyrics : '';
                    if (localLyrics !== serverLyrics) {
                      syncAudioParams({ lyrics: localLyrics });
                    }
                  }}
                  onKeyDown={(e) => {
                    if (e.key === 'Enter' && (e.metaKey || e.ctrlKey)) {
                      e.preventDefault();
                      void handleRunGenerate();
                    }
                  }}
                  rows={promptExpanded ? 6 : 2}
                  placeholder="可选：输入结构化歌词，如 [Verse] ... [Chorus] ..."
                  className="w-full resize-none bg-transparent text-[12px] leading-relaxed text-fg placeholder:text-fg-faint outline-none"
                />
              </div>
            )}

            {isSeparateMode && upstreamAudioMaxDurationSec > 60 && (
              <div className="mb-2 rounded-[7px] border border-warn/30 bg-warn/10 px-2.5 py-1 text-[11px] leading-snug text-warn">
                上游音频约 {Math.round(upstreamAudioMaxDurationSec)}s：超过 60s 建议先用音频裁剪切为 45–60s 分段以提升分轨精度
              </div>
            )}
          </div>

          <div className="flex flex-wrap items-center justify-between gap-2 pt-1">
            <div className="flex flex-wrap items-center gap-1.5">
              {/* Model Selector */}
              <div data-lumen-popover="model" className="relative">
                <button
                  type="button"
                  onClick={() => {
                    setModelMenuOpen((v) => !v);
                    setPurposeMenuOpen(false);
                    setVoiceMenuOpen(false);
                    setEmotionMenuOpen(false);
                    setLangMenuOpen(false);
                    setSettingsMenuOpen(false);
                  }}
                  className={`inline-flex h-[26px] items-center gap-1.5 rounded-[6px] border px-2.5 text-[12px] font-medium transition-colors cursor-pointer ${
                    modelMenuOpen
                      ? 'border-accent/40 bg-accent-soft text-accent'
                      : 'border-line bg-control text-fg-muted hover:border-line-strong hover:text-fg'
                  }`}
                >
                  <Activity className="h-3.5 w-3.5 shrink-0 text-mod-audio" strokeWidth={1.75} />
                  <span>{activeModelMeta.label}</span>
                  <ChevronDown className="h-3 w-3 opacity-70" strokeWidth={1.75} />
                </button>

                {modelMenuOpen && (
                  <div
                    style={{ zIndex: LAYERS.INLINE_POPOVER }}
                    className={`${menuPopDirectionCls} nodrag nopan absolute left-0 max-h-[340px] w-[284px] overflow-y-auto overscroll-contain rounded-[12px] border border-line-strong bg-elevated p-1.5 shadow-lm-lg`}
                  >
                    {AUDIO_MODELS.map((m, idx) => {
                      const isSel = m.id === selectedModel;
                      const prevModel = idx > 0 ? AUDIO_MODELS[idx - 1] : null;
                      const showVoiceCloneDivider =
                        Boolean(m.isVoiceClone) && !prevModel?.isVoiceClone;
                      const isProviderReady =
                        !providerStatus.loaded ||
                        isNodeModelProviderConfigured('audio', m.id, providerStatus);
                      const missingHint = !isProviderReady
                        ? getMissingProviderHintForNodeModel('audio', m.id)
                        : '';
                      return (
                        <div key={m.id}>
                          {showVoiceCloneDivider && (
                            <div className="my-1.5 flex items-center gap-1.5 border-t border-line px-2 pt-2 text-[10px] font-medium text-fg-faint">
                              <Sparkles className="h-3 w-3 text-accent" />
                              <span>专业声音复刻（高保真克隆）</span>
                            </div>
                          )}
                          <button
                            type="button"
                            aria-disabled={!isProviderReady || undefined}
                            title={missingHint || undefined}
                            onClick={() => {
                              const curStatus = useRuntimeStore.getState().providerStatus;
                              if (
                                curStatus.loaded &&
                                !isNodeModelProviderConfigured('audio', m.id, curStatus)
                              ) {
                                setModelMenuOpen(false);
                                showToast(getMissingProviderHintForNodeModel('audio', m.id), 'info');
                                openSettingsModal(true, 'providers');
                                return;
                              }
                              if (m.id === selectedModel) {
                                setModelMenuOpen(false);
                                return;
                              }
                              const nextCaps = getAudioModelCapabilities(m.id);
                              const nextIs15 = isSeedAudio15Model(m.id);
                              const nextIsVc = isVoiceCloneAudioModel(m.id);
                              const involvesVc = isVoiceClone || nextIsVc;
                              const nextPurpose: AudioPurpose = nextIsVc
                                ? 'voice'
                                : isPurposeSupportedByAudioCaps(purpose, nextCaps)
                                  ? purpose
                                  : pickDefaultPurposeForAudioCaps(nextCaps, nextIs15);
                              const rawCurPrompt = promptDirtyRef.current
                                ? localPromptRef.current
                                : localPromptRef.current || (data.prompt ?? '');
                              const promptSwitch = resolveAudioPromptForModelSwitch(
                                id,
                                m.id,
                                nextPurpose,
                                rawCurPrompt,
                              );
                              const nextPromptPatch =
                                promptSwitch.action !== 'unchanged'
                                  ? promptSwitch.nextPrompt
                                  : undefined;
                              if (nextPromptPatch !== undefined) {
                                promptDirtyRef.current = false;
                                localPromptRef.current = nextPromptPatch;
                                setLocalPrompt(nextPromptPatch);
                              }
                              const curVoiceProvider =
                                voiceId && voiceId !== 'auto'
                                  ? getVoicePresetProvider(voiceId)
                                  : null;
                              const nextVoice = involvesVc
                                ? nextIsVc
                                  ? ''
                                  : 'auto'
                                : curVoiceProvider && curVoiceProvider !== nextCaps.provider
                                  ? 'auto'
                                  : !nextIs15 &&
                                      (voiceId.startsWith('speaker://') ||
                                        voiceId.startsWith('file://') ||
                                        voiceId.startsWith('vcl_') ||
                                        voiceId.startsWith('S_'))
                                    ? 'auto'
                                    : undefined;
                              const nextFormat: AudioFormat | undefined = isQwen3TtsVcModel(m.id)
                                ? 'wav'
                                : isMiniMaxMusicModel(m.id)
                                  ? 'mp3'
                                  : (isCosyVoiceAudioModel(m.id) || isMiniMaxSpeechModel(m.id)) &&
                                      audioFormat === 'ogg_opus'
                                    ? 'wav'
                                    : undefined;
                              setSelectedModel(m.id);
                              setModelMenuOpen(false);
                              setEmotionMenuOpen(false);
                              setIclOverwritePending(null);
                              if (nextPurpose !== purpose) {
                                setPurpose(nextPurpose);
                              }
                              if (nextFormat !== undefined && nextFormat !== audioFormat) {
                                setAudioFormat(nextFormat);
                              }
                              if (involvesVc) {
                                setVoiceCloneId('');
                                setSpeakerSlotId('');
                                setVoiceId(nextIsVc ? '' : 'auto');
                                setCustomVoiceInput('');
                              } else if (nextVoice !== undefined) {
                                setVoiceId(nextVoice);
                                setCustomVoiceInput('');
                              }
                              if (!nextIs15) {
                                setLangMenuOpen(false);
                                cleanupIncompatibleIncomingEdges(m.id, nextPurpose, 'model', m.label);
                              }
                              const nextParams = buildCleanAudioParams({
                                base: data.params ?? {},
                                nextModel: m.id,
                                nextPurpose,
                                ...(nextFormat !== undefined ? { nextFormat } : {}),
                                ...(nextVoice !== undefined ? { nextVoice } : {}),
                                ...(involvesVc
                                  ? {
                                      nextVoiceCloneId: null,
                                      nextSpeakerId: null,
                                      nextVoiceRefAudioUrl: null,
                                    }
                                  : {}),
                              });
                              updateNodeData(id, {
                                model: m.id,
                                params: nextParams,
                                ...(nextPromptPatch !== undefined
                                  ? { prompt: nextPromptPatch }
                                  : {}),
                              });
                              if (promptSwitch.action === 'extracted') {
                                showToast(
                                  '已自动提取纯朗读台词（该语音引擎将直接合成朗读文本）',
                                  'info',
                                );
                              } else if (promptSwitch.action === 'restored') {
                                showToast('已恢复原导演提示词', 'info');
                              } else if (promptSwitch.action !== 'unchanged') {
                                showToast('已自动清理跨引擎不兼容的语气标记', 'info');
                              }
                            }}
                            className={`flex w-full items-center justify-between gap-2 rounded-[8px] px-2.5 py-2 text-left transition-colors ${
                              !isProviderReady
                                ? 'opacity-50 hover:bg-hover/60 cursor-pointer'
                                : isSel
                                  ? 'bg-control cursor-pointer'
                                  : 'hover:bg-hover cursor-pointer'
                            }`}
                          >
                            <div className="min-w-0 flex-1">
                              <div className="flex items-center gap-1.5 text-[13px] font-medium text-fg">
                                <Activity
                                  className="h-3.5 w-3.5 shrink-0 text-mod-audio"
                                  strokeWidth={1.75}
                                />
                                <span className="truncate">{m.label}</span>
                                {m.recommended && (
                                  <span className="shrink-0 rounded-[4px] bg-accent-soft px-1 py-0.5 text-[10px] font-medium text-accent">
                                    推荐
                                  </span>
                                )}
                              </div>
                              <div className="mt-1 flex flex-wrap items-center gap-1">
                                {m.tags.map((tag) => (
                                  <span
                                    key={tag}
                                    className="rounded-[5px] border border-line bg-panel px-1.5 py-0.5 text-[11px] text-fg-faint"
                                  >
                                    {tag}
                                  </span>
                                ))}
                              </div>
                              {missingHint && (
                                <div className="mt-1 text-[11px] text-warn">{missingHint}</div>
                              )}
                            </div>
                            {isSel && (
                              <Check className="h-3.5 w-3.5 shrink-0 text-accent" strokeWidth={2} />
                            )}
                          </button>
                        </div>
                      );
                    })}
                  </div>
                )}
              </div>

              {/* Purpose Selector (hidden for voice-clone models which are locked to voice cloning) */}
              {!isVoiceClone && (
                <div data-lumen-popover="purpose" className="relative">
                  <button
                    type="button"
                    disabled={availablePurposeOptions.length <= 1}
                    onClick={() => {
                      if (availablePurposeOptions.length <= 1) return;
                      setPurposeMenuOpen((v) => !v);
                      setModelMenuOpen(false);
                      setVoiceMenuOpen(false);
                      setEmotionMenuOpen(false);
                      setLangMenuOpen(false);
                      setSettingsMenuOpen(false);
                    }}
                    title={
                      availablePurposeOptions.length <= 1
                        ? `当前引擎专属任务：${activePurposeMeta.label}`
                        : '切换音频任务类型'
                    }
                    className={`inline-flex h-[26px] items-center gap-1.5 rounded-[6px] border px-2.5 text-[12px] font-medium transition-colors ${
                      availablePurposeOptions.length <= 1
                        ? 'border-line bg-control/75 text-fg-muted cursor-default'
                        : purposeMenuOpen
                          ? 'border-accent/40 bg-accent-soft text-accent cursor-pointer'
                          : 'border-line bg-control text-fg-muted hover:border-line-strong hover:text-fg cursor-pointer'
                    }`}
                  >
                    <ActivePurposeIcon className="h-3.5 w-3.5 shrink-0" strokeWidth={1.75} />
                    <span>{activePurposeMeta.label}</span>
                  </button>

                  {purposeMenuOpen && (
                    <div
                      style={{ zIndex: LAYERS.INLINE_POPOVER }}
                      className={`${menuPopDirectionCls} absolute left-0 w-[240px] rounded-[12px] border border-line-strong bg-elevated p-1.5 shadow-lm-lg`}
                    >
                      {availablePurposeOptions.map((opt) => {
                        const isSel = opt.id === purpose;
                        const PIcon = opt.Icon;
                        return (
                          <button
                            key={opt.id}
                            type="button"
                            onClick={() => {
                              if (opt.id === 'dubbing') {
                                stopDictation({ discardPending: true });
                                setAtMatch(null);
                              } else {
                                setLangMenuOpen(false);
                              }
                              const nextIncVideo =
                                opt.id === 'dubbing'
                                  ? true
                                  : purpose === 'dubbing'
                                    ? false
                                    : includeVideo;
                              const rawCurPrompt = promptDirtyRef.current
                                ? localPromptRef.current
                                : localPromptRef.current || (data.prompt ?? '');
                              const promptSwitch = resolveAudioPromptForModelSwitch(
                                id,
                                selectedModel,
                                opt.id,
                                rawCurPrompt,
                              );
                              const nextPromptPatch =
                                promptSwitch.action !== 'unchanged'
                                  ? promptSwitch.nextPrompt
                                  : undefined;
                              if (nextPromptPatch !== undefined) {
                                promptDirtyRef.current = false;
                                localPromptRef.current = nextPromptPatch;
                                setLocalPrompt(nextPromptPatch);
                              }
                              setPurpose(opt.id);
                              setIncludeVideo(nextIncVideo);
                              setPurposeMenuOpen(false);
                              cleanupIncompatibleIncomingEdges(
                                selectedModel,
                                opt.id,
                                'purpose',
                                opt.label,
                              );
                              if (nextPromptPatch !== undefined) {
                                updateNodeData(id, {
                                  prompt: nextPromptPatch,
                                  params: buildCleanAudioParams({
                                    base: data.params ?? {},
                                    nextPurpose: opt.id,
                                    nextIncludeVideo: nextIncVideo,
                                  }),
                                });
                                showToast(
                                  promptSwitch.action === 'restored'
                                    ? '已恢复原导演提示词'
                                    : '已自动提取纯朗读台词（复刻引擎会逐字朗读文本）',
                                  'info',
                                );
                              } else {
                                syncAudioParams({ purpose: opt.id, include_video: nextIncVideo });
                              }
                            }}
                            className={`flex w-full items-center justify-between gap-2 rounded-[8px] px-2.5 py-2 text-left transition-colors cursor-pointer ${
                              isSel ? 'bg-control' : 'hover:bg-hover'
                            }`}
                          >
                            <div className="flex min-w-0 items-center gap-2.5">
                              <PIcon className="h-4 w-4 shrink-0 text-fg-muted" strokeWidth={1.75} />
                              <div className="min-w-0">
                                <div className="text-[12px] font-medium text-fg">{opt.label}</div>
                                <div className="truncate text-[11px] text-fg-faint">{opt.desc}</div>
                              </div>
                            </div>
                            {isSel && (
                              <Check className="h-3.5 w-3.5 shrink-0 text-accent" strokeWidth={2} />
                            )}
                          </button>
                        );
                      })}
                    </div>
                  )}
                </div>
              )}

              {/* Dubbing Target Language Selector (Seed Audio 1.5 视频翻配) */}
              {isDubbingMode && (
                <div data-lumen-popover="lang" className="relative">
                  <button
                    type="button"
                    onClick={() => {
                      setLangMenuOpen((v) => !v);
                      setModelMenuOpen(false);
                      setPurposeMenuOpen(false);
                      setVoiceMenuOpen(false);
                      setEmotionMenuOpen(false);
                      setSettingsMenuOpen(false);
                    }}
                    title="选择视频翻配目标语种（支持 30 种语言）"
                    className={`inline-flex h-[26px] items-center gap-1.5 rounded-[6px] border px-2.5 text-[12px] font-medium transition-colors cursor-pointer ${
                      langMenuOpen
                        ? 'border-accent/40 bg-accent-soft text-accent'
                        : 'border-line bg-control text-fg-muted hover:border-line-strong hover:text-fg'
                    }`}
                  >
                    <Languages className="h-3.5 w-3.5 shrink-0" strokeWidth={1.75} />
                    <span className="max-w-[96px] truncate">{activeLangMeta.label}</span>
                  </button>

                  {langMenuOpen && (
                    <div
                      style={{ zIndex: LAYERS.INLINE_POPOVER }}
                      className={`${menuPopDirectionCls} nodrag nopan absolute left-0 max-h-[240px] w-[224px] overflow-y-auto overscroll-contain rounded-[12px] border border-line-strong bg-elevated p-1.5 shadow-lm-lg`}
                    >
                      {AUDIO_DUBBING_LANGUAGES.map((lang) => {
                        const isSel = lang.code === targetLanguage;
                        return (
                          <button
                            key={lang.code}
                            type="button"
                            onClick={() => {
                              setTargetLanguage(lang.code);
                              setLangMenuOpen(false);
                              syncAudioParams({ target_language: lang.code });
                            }}
                            className={`flex w-full items-center justify-between gap-2 rounded-[8px] px-2.5 py-1.5 text-left text-[12px] transition-colors cursor-pointer ${
                              isSel ? 'bg-control font-medium text-fg' : 'text-fg-muted hover:bg-hover hover:text-fg'
                            }`}
                          >
                            <span className="truncate">{lang.label}</span>
                            {isSel && (
                              <Check className="h-3.5 w-3.5 shrink-0 text-accent" strokeWidth={2} />
                            )}
                          </button>
                        );
                      })}
                    </div>
                  )}
                </div>
              )}

              {/* Voice Preset / My Voice Clones Selector */}
              {(purpose === 'voice' || isVoiceClone) && (
                <div data-lumen-popover="voice" className="relative">
                  <button
                    type="button"
                    disabled={isVoiceLockedByImage}
                    onClick={() => {
                      if (isVoiceLockedByImage) return;
                      setVoiceMenuOpen((v) => {
                        const nextOpen = !v;
                        if (nextOpen) {
                          if (isVoiceClone) {
                            setCustomVoiceInput(
                              isVolcIcl
                                ? speakerSlotId
                                : voiceCloneId || (hasCustomVcVoice ? voiceId : ''),
                            );
                          } else {
                            setCustomVoiceInput(
                              voiceId === 'auto' || modelVoiceOptions.some((o) => o.id === voiceId)
                                ? ''
                                : voiceId,
                            );
                          }
                        }
                        return nextOpen;
                      });
                      setModelMenuOpen(false);
                      setPurposeMenuOpen(false);
                      setEmotionMenuOpen(false);
                      setLangMenuOpen(false);
                      setSettingsMenuOpen(false);
                    }}
                    title={
                      isVoiceLockedByImage
                        ? '已接入参考人物图（TI2A 模式），音色由画面自动匹配；如需手动选音色请先断开参考图'
                        : isVoiceClone
                          ? '选择我的复刻音色或填写自定义槽位 ID'
                          : `选择配音音色（当前：${voiceId}）`
                    }
                    className={`inline-flex h-[26px] items-center gap-1.5 rounded-[6px] border px-2.5 text-[12px] font-medium transition-colors ${
                      isVoiceLockedByImage
                        ? 'border-line bg-control/60 text-fg-faint opacity-60 cursor-not-allowed'
                        : voiceMenuOpen
                          ? 'border-accent/40 bg-accent-soft text-accent cursor-pointer'
                          : 'border-line bg-control text-fg-muted hover:border-line-strong hover:text-fg cursor-pointer'
                    }`}
                  >
                    <Mic className="h-3.5 w-3.5 shrink-0" strokeWidth={1.75} />
                    <span className="max-w-[108px] truncate">
                      {isVoiceLockedByImage ? '参考图匹配' : activeVoiceLabel}
                    </span>
                  </button>

                  {voiceMenuOpen && !isVoiceLockedByImage && (
                    <div
                      style={{ zIndex: LAYERS.INLINE_POPOVER }}
                      className={`${menuPopDirectionCls} nodrag nopan absolute left-0 max-h-[340px] w-[288px] overflow-y-auto overscroll-contain rounded-[12px] border border-line-strong bg-elevated p-1.5 shadow-lm-lg`}
                    >
                      {isVoiceClone ? (
                        <>
                          <div className="mb-1 flex items-center justify-between px-2 py-1">
                            <span className="text-[11px] font-semibold text-fg">
                              我的复刻音色
                            </span>
                            <button
                              type="button"
                              disabled={voiceClonesLoading}
                              onClick={() => refreshVoiceClones()}
                              title="刷新复刻音色列表"
                              className="inline-flex h-5 w-5 items-center justify-center rounded-[5px] text-fg-faint hover:bg-control hover:text-fg disabled:opacity-40 cursor-pointer"
                            >
                              <RefreshCw
                                className={`h-3 w-3 ${voiceClonesLoading ? 'animate-spin' : ''}`}
                              />
                            </button>
                          </div>

                          <button
                            type="button"
                            onClick={() => {
                              setVoiceCloneId('');
                              setSpeakerSlotId('');
                              setVoiceId('');
                              setIclOverwritePending(null);
                              setVoiceMenuOpen(false);
                              syncAudioParams({
                                voice_clone_id: null,
                                speaker_id: null,
                                voice_reference_audio_url: null,
                                voice_id: '',
                              });
                            }}
                            className={`flex w-full items-center justify-between gap-2 rounded-[8px] px-2.5 py-1.5 text-left transition-colors cursor-pointer ${
                              !voiceCloneId && !speakerSlotId && !hasCustomVcVoice
                                ? 'bg-control'
                                : 'hover:bg-hover'
                            }`}
                          >
                            <div className="min-w-0 flex-1">
                              <div className="text-[12px] font-medium text-fg">
                                使用连入参考音频实时复刻
                              </div>
                              <div className="truncate text-[10px] text-fg-faint">
                                自动命中 SHA-256 缓存，相同参考音免重复注册
                              </div>
                            </div>
                            {!voiceCloneId && !speakerSlotId && !hasCustomVcVoice && (
                              <Check className="h-3.5 w-3.5 shrink-0 text-accent" strokeWidth={2} />
                            )}
                          </button>

                          <div className="my-1.5 border-t border-line" />

                          {voiceClonesLoading &&
                          matchingVoiceClones.length === 0 &&
                          otherModelVoiceClones.length === 0 ? (
                            <div className="flex items-center justify-center gap-1.5 py-4 text-[11px] text-fg-faint">
                              <Loader2 className="h-3.5 w-3.5 animate-spin" />
                              <span>加载复刻音色中...</span>
                            </div>
                          ) : matchingVoiceClones.length === 0 &&
                            otherModelVoiceClones.length === 0 ? (
                            <div className="px-2.5 py-3 text-center text-[11px] leading-relaxed text-fg-faint">
                              暂无已保存的复刻音色。可在音频工坊点击「选段复刻」，或连入纯音频直接生成自动缓存。
                            </div>
                          ) : (
                            <div className="space-y-0.5">
                              {matchingVoiceClones.length === 0 ? (
                                <div className="px-2.5 py-2 text-center text-[11px] leading-relaxed text-fg-faint">
                                  当前引擎（{activeModelMeta.label}）暂无已保存复刻音色
                                </div>
                              ) : (
                                matchingVoiceClones.map((vc) => {
                                  const isSel = voiceCloneId === vc.id;
                                  const auditionKey = `vc-item:${vc.id}`;
                                  const isAuditionPlaying = activeAuditionId === auditionKey;
                                  const isReady = vc.status === 'ready';
                                  const modelShort = getShortNodeModelLabel(
                                    'audio',
                                    vc.model_spec || vc.target_model,
                                  );
                                  return (
                                    <div
                                      key={vc.id}
                                      className={`flex items-center gap-1.5 rounded-[8px] px-2 py-1.5 transition-colors ${
                                        isSel ? 'bg-control' : 'hover:bg-hover'
                                      }`}
                                    >
                                      {vc.source_audio_url ? (
                                        <button
                                          type="button"
                                          onClick={(e) => {
                                            e.stopPropagation();
                                            useAudioPlaybackStore
                                              .getState()
                                              .toggle(
                                                auditionKey,
                                                vc.source_audio_url!,
                                                vc.source_duration_sec ?? undefined,
                                              );
                                          }}
                                          title={isAuditionPlaying ? '停止试听' : '试听参考音'}
                                          className="flex h-6 w-6 shrink-0 items-center justify-center rounded-[6px] border border-line bg-panel text-fg-muted transition-colors hover:border-accent/40 hover:text-accent cursor-pointer"
                                        >
                                          {isAuditionPlaying ? (
                                            <Pause className="h-3 w-3" />
                                          ) : (
                                            <Play className="h-3 w-3 fill-current" />
                                          )}
                                        </button>
                                      ) : (
                                        <span className="flex h-6 w-6 shrink-0 items-center justify-center rounded-[6px] border border-line bg-panel text-fg-faint">
                                          <Mic className="h-3 w-3" />
                                        </span>
                                      )}

                                      <button
                                        type="button"
                                        disabled={!isReady}
                                        onClick={() => {
                                          setVoiceCloneId(vc.id);
                                          setSpeakerSlotId('');
                                          setVoiceId('');
                                          setIclOverwritePending(null);
                                          setVoiceMenuOpen(false);
                                          syncAudioParams({
                                            voice_clone_id: vc.id,
                                            speaker_id: null,
                                            voice_id: '',
                                            voice_reference_audio_url: vc.source_audio_url ?? null,
                                          });
                                        }}
                                        className="flex min-w-0 flex-1 items-center justify-between gap-2 text-left disabled:opacity-50 cursor-pointer disabled:cursor-not-allowed"
                                      >
                                        <div className="min-w-0">
                                          <div className="truncate text-[12px] font-medium text-fg">
                                            {vc.name}
                                          </div>
                                          <div className="truncate text-[10px] text-fg-faint tabular-nums">
                                            {modelShort}
                                            {typeof vc.source_duration_sec === 'number' &&
                                            vc.source_duration_sec > 0
                                              ? ` · ${vc.source_duration_sec.toFixed(1)}s`
                                              : ''}
                                            {!isReady ? ` · ${vc.status}` : ''}
                                          </div>
                                        </div>
                                        {isSel && (
                                          <Check
                                            className="h-3.5 w-3.5 shrink-0 text-accent"
                                            strokeWidth={2}
                                          />
                                        )}
                                      </button>
                                    </div>
                                  );
                                })
                              )}

                              {otherModelVoiceClones.length > 0 && (
                                <>
                                  <div className="mt-1.5 border-t border-line px-2 pt-1.5 pb-0.5 text-[10px] font-medium text-fg-faint">
                                    其他模型音色（点击自动切换引擎）
                                  </div>
                                  {otherModelVoiceClones.map((vc) => {
                                    const targetVcModel = resolveCanonicalNodeModel(
                                      'audio',
                                      vc.model_spec || vc.target_model,
                                    );
                                    const targetModelMeta = AUDIO_MODELS.find(
                                      (m) => m.id === targetVcModel && m.isVoiceClone,
                                    );
                                    const isTargetConfigured =
                                      !providerStatus.loaded ||
                                      isNodeModelProviderConfigured(
                                        'audio',
                                        targetVcModel,
                                        providerStatus,
                                      );
                                    const canSwitchModel =
                                      vc.status === 'ready' &&
                                      Boolean(targetModelMeta) &&
                                      isTargetConfigured;
                                    const auditionKey = `vc-item:${vc.id}`;
                                    const isAuditionPlaying = activeAuditionId === auditionKey;
                                    const modelShort = getShortNodeModelLabel(
                                      'audio',
                                      targetVcModel,
                                    );
                                    return (
                                      <div
                                        key={vc.id}
                                        className="flex items-center gap-1.5 rounded-[8px] px-2 py-1.5 opacity-75 transition-opacity hover:bg-hover hover:opacity-100"
                                      >
                                        {vc.source_audio_url ? (
                                          <button
                                            type="button"
                                            onClick={(e) => {
                                              e.stopPropagation();
                                              useAudioPlaybackStore
                                                .getState()
                                                .toggle(
                                                  auditionKey,
                                                  vc.source_audio_url!,
                                                  vc.source_duration_sec ?? undefined,
                                                );
                                            }}
                                            title={isAuditionPlaying ? '停止试听' : '试听参考音'}
                                            className="flex h-6 w-6 shrink-0 items-center justify-center rounded-[6px] border border-line bg-panel text-fg-muted transition-colors hover:border-accent/40 hover:text-accent cursor-pointer"
                                          >
                                            {isAuditionPlaying ? (
                                              <Pause className="h-3 w-3" />
                                            ) : (
                                              <Play className="h-3 w-3 fill-current" />
                                            )}
                                          </button>
                                        ) : (
                                          <span className="flex h-6 w-6 shrink-0 items-center justify-center rounded-[6px] border border-line bg-panel text-fg-faint">
                                            <Mic className="h-3 w-3" />
                                          </span>
                                        )}

                                        <button
                                          type="button"
                                          disabled={!canSwitchModel}
                                          title={
                                            canSwitchModel
                                              ? `切换引擎至 ${targetModelMeta!.label} 并绑定该音色`
                                              : '该音色暂不可用'
                                          }
                                          onClick={() => {
                                            if (!targetModelMeta) return;
                                            const nextFmt: AudioFormat | undefined =
                                              isQwen3TtsVcModel(targetVcModel)
                                                ? 'wav'
                                                : isCosyVoiceAudioModel(targetVcModel) &&
                                                    audioFormat === 'ogg_opus'
                                                  ? 'wav'
                                                  : undefined;
                                            const rawCurPrompt = promptDirtyRef.current
                                              ? localPromptRef.current
                                              : localPromptRef.current || (data.prompt ?? '');
                                            const promptSwitch = resolveAudioPromptForModelSwitch(
                                              id,
                                              targetVcModel,
                                              'voice',
                                              rawCurPrompt,
                                            );
                                            const nextPromptPatch =
                                              promptSwitch.action !== 'unchanged'
                                                ? promptSwitch.nextPrompt
                                                : undefined;
                                            if (nextPromptPatch !== undefined) {
                                              promptDirtyRef.current = false;
                                              localPromptRef.current = nextPromptPatch;
                                              setLocalPrompt(nextPromptPatch);
                                            }
                                            setSelectedModel(targetVcModel);
                                            setPurpose('voice');
                                            if (nextFmt !== undefined && nextFmt !== audioFormat) {
                                              setAudioFormat(nextFmt);
                                            }
                                            setVoiceCloneId(vc.id);
                                            setSpeakerSlotId('');
                                            setVoiceId('');
                                            setCustomVoiceInput('');
                                            setIclOverwritePending(null);
                                            setVoiceMenuOpen(false);
                                            cleanupIncompatibleIncomingEdges(
                                              targetVcModel,
                                              'voice',
                                              'model',
                                              targetModelMeta.label,
                                            );
                                            const nextParams = buildCleanAudioParams({
                                              base: data.params ?? {},
                                              nextModel: targetVcModel,
                                              nextPurpose: 'voice',
                                              ...(nextFmt !== undefined
                                                ? { nextFormat: nextFmt }
                                                : {}),
                                              nextVoiceCloneId: vc.id,
                                              nextSpeakerId: null,
                                              nextVoice: '',
                                              nextVoiceRefAudioUrl: vc.source_audio_url ?? null,
                                            });
                                            updateNodeData(id, {
                                              model: targetVcModel,
                                              params: nextParams,
                                              ...(nextPromptPatch !== undefined
                                                ? { prompt: nextPromptPatch }
                                                : {}),
                                            });
                                            showToast(
                                              promptSwitch.action === 'extracted'
                                                ? `已自动切换至 ${targetModelMeta.label} 并绑定音色「${vc.name}」 · 已自动提取纯朗读台词（复刻引擎会逐字朗读文本）`
                                                : `已自动切换至 ${targetModelMeta.label} 并绑定音色「${vc.name}」`,
                                              'info',
                                            );
                                          }}
                                          className="flex min-w-0 flex-1 items-center justify-between gap-2 text-left disabled:opacity-50 cursor-pointer disabled:cursor-not-allowed"
                                        >
                                          <div className="min-w-0">
                                            <div className="truncate text-[12px] font-medium text-fg">
                                              {vc.name}
                                            </div>
                                            <div className="truncate text-[10px] text-fg-faint tabular-nums">
                                              {modelShort}
                                              {typeof vc.source_duration_sec === 'number' &&
                                              vc.source_duration_sec > 0
                                                ? ` · ${vc.source_duration_sec.toFixed(1)}s`
                                                : ''}
                                              {vc.status !== 'ready' ? ` · ${vc.status}` : ''}
                                            </div>
                                          </div>
                                        </button>
                                      </div>
                                    );
                                  })}
                                </>
                              )}
                            </div>
                          )}

                          {/* Optional Volcengine ICL 2.0 S_... Speaker Slot or custom vcl_... ID */}
                          {(() => {
                            const customVoiceCheck = validateCustomAudioVoiceId(
                              customVoiceInput,
                              selectedModel,
                            );
                            const showCustomVoiceError =
                              customVoiceInput.trim().length > 0 && !customVoiceCheck.valid;
                            return (
                              <div className="mt-1.5 border-t border-line px-1.5 pt-2 pb-1">
                                <div className="mb-1 text-[10px] font-medium text-fg-faint">
                                  {isVolcIcl
                                    ? '指定火山 ICL 2.0 槽位 ID（S_... / vcl_...，留空用设置默认值）'
                                    : isCosyVoiceVc
                                      ? '手动输入复刻音色 ID（vcl_... 或 cosyvoice-...）'
                                      : '手动输入复刻音色 ID（vcl_... 或 qwen-tts-vc-...）'}
                                </div>
                                <div className="flex items-center gap-1">
                                  <input
                                    type="text"
                                    value={customVoiceInput}
                                    onChange={(e) => setCustomVoiceInput(e.target.value)}
                                    onKeyDown={(e) => {
                                      if (e.key === 'Escape') return;
                                      e.stopPropagation();
                                      if (e.key === 'Enter') {
                                        e.preventDefault();
                                        const trimmed = customVoiceInput.trim();
                                        if (!trimmed) {
                                          if (isVolcIcl) {
                                            setSpeakerSlotId('');
                                            syncAudioParams({ speaker_id: null });
                                          } else {
                                            setVoiceCloneId('');
                                            syncAudioParams({ voice_clone_id: null });
                                          }
                                          setVoiceMenuOpen(false);
                                          return;
                                        }
                                        if (!validateCustomAudioVoiceId(trimmed, selectedModel).valid)
                                          return;
                                        if (isVolcIcl && trimmed.startsWith('S_')) {
                                          setVoiceCloneId('');
                                          setSpeakerSlotId(trimmed);
                                          setVoiceId('');
                                          syncAudioParams({
                                            voice_clone_id: null,
                                            voice_reference_audio_url: null,
                                            speaker_id: trimmed,
                                            voice_id: '',
                                          });
                                        } else if (trimmed.startsWith('vcl_')) {
                                          setVoiceCloneId(trimmed);
                                          setSpeakerSlotId('');
                                          setVoiceId('');
                                          syncAudioParams({
                                            voice_clone_id: trimmed,
                                            speaker_id: null,
                                            voice_id: '',
                                          });
                                        } else {
                                          setVoiceCloneId('');
                                          setSpeakerSlotId('');
                                          setVoiceId(trimmed);
                                          syncAudioParams({
                                            voice_clone_id: null,
                                            speaker_id: null,
                                            voice_id: trimmed,
                                          });
                                        }
                                        setVoiceMenuOpen(false);
                                      }
                                    }}
                                    placeholder={isVolcIcl ? 'S_xxxxxxxx' : 'vcl_...'}
                                    aria-invalid={showCustomVoiceError}
                                    className={`h-7 min-w-0 flex-1 rounded-[6px] border bg-control px-2 font-mono text-[11px] text-fg placeholder:text-fg-faint outline-none ${
                                      showCustomVoiceError
                                        ? 'border-danger focus:border-danger'
                                        : 'border-line focus:border-accent'
                                    }`}
                                  />
                                  <button
                                    type="button"
                                    disabled={
                                      customVoiceInput.trim().length > 0 && !customVoiceCheck.valid
                                    }
                                    onClick={() => {
                                      const trimmed = customVoiceInput.trim();
                                      if (!trimmed) {
                                        if (isVolcIcl) {
                                          setSpeakerSlotId('');
                                          syncAudioParams({ speaker_id: null });
                                        } else {
                                          setVoiceCloneId('');
                                          syncAudioParams({ voice_clone_id: null });
                                        }
                                        setVoiceMenuOpen(false);
                                        return;
                                      }
                                      if (!validateCustomAudioVoiceId(trimmed, selectedModel).valid)
                                        return;
                                      if (isVolcIcl && trimmed.startsWith('S_')) {
                                        setVoiceCloneId('');
                                        setSpeakerSlotId(trimmed);
                                        setVoiceId('');
                                        syncAudioParams({
                                          voice_clone_id: null,
                                          voice_reference_audio_url: null,
                                          speaker_id: trimmed,
                                          voice_id: '',
                                        });
                                      } else if (trimmed.startsWith('vcl_')) {
                                        setVoiceCloneId(trimmed);
                                        setSpeakerSlotId('');
                                        setVoiceId('');
                                        syncAudioParams({
                                          voice_clone_id: trimmed,
                                          speaker_id: null,
                                          voice_id: '',
                                        });
                                      } else {
                                        setVoiceCloneId('');
                                        setSpeakerSlotId('');
                                        setVoiceId(trimmed);
                                        syncAudioParams({
                                          voice_clone_id: null,
                                          speaker_id: null,
                                          voice_id: trimmed,
                                        });
                                      }
                                      setVoiceMenuOpen(false);
                                    }}
                                    className="h-7 shrink-0 rounded-[6px] border border-line bg-panel px-2 text-[11px] font-medium text-fg transition-colors hover:border-accent/50 hover:text-accent disabled:opacity-40 cursor-pointer disabled:cursor-not-allowed"
                                  >
                                    {customVoiceInput.trim() ? '应用' : '清空'}
                                  </button>
                                </div>
                                {showCustomVoiceError && customVoiceCheck.error && (
                                  <p className="mt-1 text-[10px] leading-snug text-danger">
                                    {customVoiceCheck.error}
                                  </p>
                                )}
                                {isVolcIcl && (
                                  <p className="mt-1 text-[10px] leading-snug text-warn">
                                    提示：每个 S_... 槽位限 10 次覆写训练，相同参考音自动复用缓存。
                                  </p>
                                )}
                              </div>
                            );
                          })()}
                        </>
                      ) : (
                        <>
                          {!modelVoiceOptions.some((v) => v.id === 'auto') && (
                            <button
                              type="button"
                              onClick={() => {
                                setVoiceId('auto');
                                setCustomVoiceInput('');
                                setVoiceMenuOpen(false);
                                syncAudioParams({ voice_id: 'auto' });
                              }}
                              className={`flex w-full items-center justify-between gap-2 rounded-[8px] px-2.5 py-1.5 text-left transition-colors cursor-pointer ${
                                !voiceId || voiceId === 'auto' ? 'bg-control' : 'hover:bg-hover'
                              }`}
                            >
                              <div className="min-w-0 flex-1">
                                <div className="text-[12px] font-medium text-fg">自动匹配音色</div>
                                <div className="truncate text-[11px] text-fg-faint">
                                  根据台词内容或 @角色 自动选择默认音色
                                </div>
                              </div>
                              {(!voiceId || voiceId === 'auto') && (
                                <Check
                                  className="h-3.5 w-3.5 shrink-0 text-accent"
                                  strokeWidth={2}
                                />
                              )}
                            </button>
                          )}
                          {modelVoiceOptions.map((vOpt) => {
                            const isSel =
                              vOpt.id === voiceId ||
                              (vOpt.id === 'auto' && (!voiceId || voiceId === 'auto'));
                            return (
                              <button
                                key={vOpt.id}
                                type="button"
                                onClick={() => {
                                  setVoiceId(vOpt.id);
                                  setCustomVoiceInput('');
                                  setVoiceMenuOpen(false);
                                  syncAudioParams({ voice_id: vOpt.id });
                                }}
                                className={`flex w-full items-center justify-between gap-2 rounded-[8px] px-2.5 py-1.5 text-left transition-colors cursor-pointer ${
                                  isSel ? 'bg-control' : 'hover:bg-hover'
                                }`}
                              >
                                <div className="min-w-0 flex-1">
                                  <div className="text-[12px] font-medium text-fg">{vOpt.label}</div>
                                  <div className="truncate text-[11px] text-fg-faint">{vOpt.desc}</div>
                                </div>
                                {isSel && (
                                  <Check
                                    className="h-3.5 w-3.5 shrink-0 text-accent"
                                    strokeWidth={2}
                                  />
                                )}
                              </button>
                            );
                          })}

                          {isAudio15 &&
                            (() => {
                              const customVoiceCheck = validateCustomAudioVoiceId(
                                customVoiceInput,
                                selectedModel,
                              );
                              const showCustomVoiceError =
                                customVoiceInput.trim().length > 0 && !customVoiceCheck.valid;
                              return (
                                <div className="mt-1.5 border-t border-line px-1.5 pt-2 pb-1">
                                  <div className="mb-1 text-[10px] font-medium text-fg-faint">
                                    自定义音色 ID（speaker:// 或 file://）
                                  </div>
                                  <div className="flex items-center gap-1">
                                    <input
                                      type="text"
                                      value={customVoiceInput}
                                      onChange={(e) => setCustomVoiceInput(e.target.value)}
                                      onKeyDown={(e) => {
                                        if (e.key === 'Escape') return;
                                        e.stopPropagation();
                                        if (e.key === 'Enter') {
                                          e.preventDefault();
                                          const trimmed = customVoiceInput.trim();
                                          if (
                                            !validateCustomAudioVoiceId(trimmed, selectedModel)
                                              .valid
                                          )
                                            return;
                                          setVoiceId(trimmed);
                                          setVoiceMenuOpen(false);
                                          syncAudioParams({ voice_id: trimmed });
                                        }
                                      }}
                                      placeholder="speaker://... / file://..."
                                      aria-invalid={showCustomVoiceError}
                                      className={`h-7 min-w-0 flex-1 rounded-[6px] border bg-control px-2 font-mono text-[11px] text-fg placeholder:text-fg-faint outline-none ${
                                        showCustomVoiceError
                                          ? 'border-danger focus:border-danger'
                                          : 'border-line focus:border-accent'
                                      }`}
                                    />
                                    <button
                                      type="button"
                                      disabled={!customVoiceCheck.valid}
                                      onClick={() => {
                                        const trimmed = customVoiceInput.trim();
                                        if (
                                          !validateCustomAudioVoiceId(trimmed, selectedModel).valid
                                        )
                                          return;
                                        setVoiceId(trimmed);
                                        setVoiceMenuOpen(false);
                                        syncAudioParams({ voice_id: trimmed });
                                      }}
                                      className="h-7 shrink-0 rounded-[6px] border border-line bg-panel px-2 text-[11px] font-medium text-fg transition-colors hover:border-accent/50 hover:text-accent disabled:opacity-40 cursor-pointer disabled:cursor-not-allowed"
                                    >
                                      应用
                                    </button>
                                  </div>
                                  {showCustomVoiceError && customVoiceCheck.error && (
                                    <p className="mt-1 text-[10px] leading-snug text-danger">
                                      {customVoiceCheck.error}
                                    </p>
                                  )}
                                </div>
                              );
                            })()}
                        </>
                      )}
                    </div>
                  )}
                </div>
              )}

              {/* MiniMax Speech 2.8 Emotion Selector */}
              {isMiniMaxSpeech && (
                <div data-lumen-popover="emotion" className="relative">
                  <button
                    type="button"
                    onClick={() => {
                      setEmotionMenuOpen((v) => !v);
                      setModelMenuOpen(false);
                      setPurposeMenuOpen(false);
                      setVoiceMenuOpen(false);
                      setLangMenuOpen(false);
                      setSettingsMenuOpen(false);
                    }}
                    title="选择 MiniMax Speech 2.8 配音情绪语气"
                    className={`inline-flex h-[26px] items-center gap-1.5 rounded-[6px] border px-2.5 text-[12px] font-medium transition-colors cursor-pointer ${
                      emotionMenuOpen || emotion !== 'auto'
                        ? 'border-accent/40 bg-accent-soft text-accent'
                        : 'border-line bg-control text-fg-muted hover:border-line-strong hover:text-fg'
                    }`}
                  >
                    <Smile className="h-3.5 w-3.5 shrink-0" strokeWidth={1.75} />
                    <span>情绪 · {activeEmotionMeta.label}</span>
                  </button>

                  {emotionMenuOpen && (
                    <div
                      style={{ zIndex: LAYERS.INLINE_POPOVER }}
                      className={`${menuPopDirectionCls} nodrag nopan absolute left-0 w-[212px] rounded-[12px] border border-line-strong bg-elevated p-2 shadow-lm-lg`}
                    >
                      <div className="mb-1.5 px-1 text-[11px] font-medium text-fg-faint">
                        配音情绪 (Emotion)
                      </div>
                      <div className="grid grid-cols-3 gap-1">
                        {MINIMAX_SPEECH_EMOTIONS.map((em) => {
                          const isSel = em.id === emotion;
                          return (
                            <button
                              key={em.id}
                              type="button"
                              onClick={() => {
                                setEmotion(em.id);
                                setEmotionMenuOpen(false);
                                syncAudioParams({ emotion: em.id });
                              }}
                              className={`flex h-7 items-center justify-center rounded-[7px] border text-[12px] font-medium transition-colors cursor-pointer ${
                                isSel
                                  ? 'border-accent/45 bg-accent-soft text-accent'
                                  : 'border-line bg-control text-fg-muted hover:border-line-strong hover:text-fg'
                              }`}
                            >
                              {em.label}
                            </button>
                          );
                        })}
                      </div>
                    </div>
                  )}
                </div>
              )}

              {/* MiniMax Music 3.0 Instrumental Toggle */}
              {isMiniMaxMusic && (
                <div
                  title="开启后生成纯器乐伴奏/BGM（不唱词）"
                  className={`inline-flex h-[26px] items-center gap-1.5 rounded-[6px] border px-2 text-[12px] font-medium transition-colors ${
                    isInstrumental
                      ? 'border-accent/40 bg-accent-soft text-accent'
                      : 'border-line bg-control text-fg-muted hover:border-line-strong hover:text-fg'
                  }`}
                >
                  <span>纯音乐</span>
                  <Switch
                    size="sm"
                    checked={isInstrumental}
                    ariaLabel="纯音乐模式"
                    onChange={(val) => {
                      setIsInstrumental(val);
                      syncAudioParams({ is_instrumental: val });
                    }}
                  />
                </div>
              )}

              {/* Audio Tuning & Format Popover */}
              <div data-lumen-popover="audio-settings" className="relative">
                <button
                  type="button"
                  onClick={() => {
                    setSettingsMenuOpen((v) => !v);
                    setModelMenuOpen(false);
                    setPurposeMenuOpen(false);
                    setVoiceMenuOpen(false);
                    setEmotionMenuOpen(false);
                    setLangMenuOpen(false);
                  }}
                  title="配置音频格式、语速、声调、音量与自动字幕"
                  className={`inline-flex h-[26px] items-center gap-1.5 rounded-[6px] border px-2.5 text-[12px] font-medium tabular-nums transition-colors cursor-pointer ${
                    settingsMenuOpen
                      ? 'border-accent/40 bg-accent-soft text-accent'
                      : 'border-line bg-control text-fg-muted hover:border-line-strong hover:text-fg'
                  }`}
                >
                  <SlidersHorizontal className="h-3.5 w-3.5 shrink-0" strokeWidth={1.75} />
                  <span>{tuningSummary}</span>
                </button>

                {settingsMenuOpen && (
                  <div
                    style={{ zIndex: LAYERS.INLINE_POPOVER }}
                    className={`${menuPopDirectionCls} nodrag nopan absolute left-0 max-h-[min(360px,calc(var(--lumen-stage-h,100vh)-180px))] w-[268px] max-w-[calc(var(--lumen-stage-w,100vw)-112px)] space-y-3 overflow-y-auto overscroll-contain rounded-[12px] border border-line-strong bg-elevated p-3.5 shadow-lm-lg`}
                  >
                    {supportsFormatSelect ? (
                      <div>
                        <div className="mb-1.5 flex items-center justify-between">
                          <span className="text-[11px] font-medium text-fg-faint">输出格式</span>
                          {!isDefaultTuning && (
                            <button
                              type="button"
                              onClick={() => {
                                setSpeedRatio(1.0);
                                setPitch(0);
                                setVolumeRatio(1.0);
                                setSubtitlesOn(false);
                                setDialogueEnhancement('off');
                                syncAudioParams({
                                  speed_ratio: 1.0,
                                  pitch: 0,
                                  volume_ratio: 1.0,
                                  subtitles: false,
                                  dialogue_enhancement: 'off',
                                });
                              }}
                              className="text-[11px] font-medium text-accent hover:underline cursor-pointer"
                            >
                              重置参数
                            </button>
                          )}
                        </div>
                        <SegmentedControl<AudioFormat>
                          size="sm"
                          fullWidth
                          value={effectiveAudioFormat}
                          onChange={(val) => {
                            setAudioFormat(val);
                            syncAudioParams({ format: val });
                          }}
                          options={availableFormatOptions.map((f) => ({
                            value: f.id,
                            label: f.label,
                          }))}
                        />
                      </div>
                    ) : (
                      <div className="flex items-center justify-between text-[11px] text-fg-faint">
                        <span>
                          {isMiniMaxMusic
                            ? '输出格式：MP3（44.1kHz / 256kbps）'
                            : '输出格式：WAV（Qwen3-TTS 固定）'}
                        </span>
                        {!isDefaultTuning && (
                          <button
                            type="button"
                            onClick={() => {
                              setSubtitlesOn(false);
                              syncAudioParams({ subtitles: false });
                            }}
                            className="font-medium text-accent hover:underline cursor-pointer"
                          >
                            重置参数
                          </button>
                        )}
                      </div>
                    )}

                    {hasAnyTuningSlider && (
                      <div className="space-y-2.5">
                        {supportsSpeedSlider && (
                          <div
                            title={isSpeedLockedByVideo ? '同步输出视频时语速自动锁定原速' : undefined}
                            className={`space-y-1 ${isSpeedLockedByVideo ? 'opacity-60' : ''}`}
                          >
                            <div className="flex items-center justify-between text-[12px]">
                              <span className="text-fg-muted">语速</span>
                              <span className="font-medium tabular-nums text-fg">
                                {isSpeedLockedByVideo ? '1.0x (原速)' : `${speedRatio.toFixed(1)}x`}
                              </span>
                            </div>
                            <Slider
                              min={0.5}
                              max={2.0}
                              step={0.1}
                              value={isSpeedLockedByVideo ? 1.0 : speedRatio}
                              disabled={isSpeedLockedByVideo}
                              ariaLabel="语速"
                              onChange={(val) => {
                                setSpeedRatio(val);
                                syncAudioParams({ speed_ratio: val });
                              }}
                            />
                          </div>
                        )}

                        {supportsPitchSlider && (
                          <div className="space-y-1">
                            <div className="flex items-center justify-between text-[12px]">
                              <span className="text-fg-muted">声调</span>
                              <span className="font-medium tabular-nums text-fg">
                                {pitch > 0 ? `+${pitch}` : pitch}
                              </span>
                            </div>
                            <Slider
                              min={-12}
                              max={12}
                              step={1}
                              value={pitch}
                              ariaLabel="声调"
                              onChange={(val) => {
                                setPitch(val);
                                syncAudioParams({ pitch: val });
                              }}
                            />
                          </div>
                        )}

                        {supportsVolumeSlider && (
                          <div className="space-y-1">
                            <div className="flex items-center justify-between text-[12px]">
                              <span className="text-fg-muted">音量</span>
                              <span className="font-medium tabular-nums text-fg">
                                {volumeRatio.toFixed(1)}x
                              </span>
                            </div>
                            <Slider
                              min={0.5}
                              max={2.0}
                              step={0.1}
                              value={volumeRatio}
                              ariaLabel="音量"
                              onChange={(val) => {
                                setVolumeRatio(val);
                                syncAudioParams({ volume_ratio: val });
                              }}
                            />
                          </div>
                        )}
                      </div>
                    )}

                    {isDubbingMode && (
                      <div title="压低背景音">
                        <div className="mb-1.5 text-[11px] font-medium text-fg-faint">
                          人声增强
                        </div>
                        <SegmentedControl<AudioDialogueEnhancement>
                          size="sm"
                          fullWidth
                          value={dialogueEnhancement}
                          onChange={(val) => {
                            setDialogueEnhancement(val);
                            syncAudioParams({ dialogue_enhancement: val });
                          }}
                          options={AUDIO_DIALOGUE_ENHANCEMENT_OPTIONS.map((o) => ({
                            value: o.value,
                            label: o.label,
                          }))}
                        />
                      </div>
                    )}

                    {isAudio15 && (isDubbingMode || hasUpstreamVideoRef) && !isSeparateMode && (
                      <div className="flex items-center justify-between gap-3 border-t border-line pt-2.5">
                        <span className="text-[12px] text-fg-muted">
                          {isDubbingMode ? '同步输出「翻配视频」节点' : '同步输出「配音视频」节点'}
                        </span>
                        <Switch
                          size="sm"
                          checked={includeVideo}
                          ariaLabel="同步输出视频节点"
                          onChange={(val) => {
                            setIncludeVideo(val);
                            syncAudioParams({ include_video: val });
                          }}
                        />
                      </div>
                    )}

                    {!isSeparateMode && (
                      <div className="flex items-center justify-between gap-3 border-t border-line pt-2.5">
                        <span className="text-[12px] text-fg-muted">
                          {isDubbingMode ? '自动生成「双语字幕」节点' : '自动生成「音频字幕」节点'}
                        </span>
                        <Switch
                          size="sm"
                          checked={subtitlesOn}
                          ariaLabel="自动生成音频字幕节点"
                          onChange={(val) => {
                            setSubtitlesOn(val);
                            syncAudioParams({ subtitles: val });
                          }}
                        />
                      </div>
                    )}
                  </div>
                )}
              </div>
            </div>

            {isDubbingMode ? (
              <div className="flex items-center gap-1">
                <button
                  type="button"
                  disabled={(!hasUpstreamVideoRef && !isBusy) || isBusy}
                  onMouseDown={(e) => e.preventDefault()}
                  onClick={() => void handleRunGenerate()}
                  title="开始视频翻配 (Enter)"
                  aria-label="开始视频翻配 (Enter)"
                  className="lm-press ml-0.5 inline-flex h-8 w-8 shrink-0 items-center justify-center rounded-full bg-cta text-cta-fg shadow-lm-cta transition-all hover:bg-cta-hover disabled:pointer-events-none disabled:opacity-45 cursor-pointer"
                >
                  {isBusy ? (
                    <Loader2 className="h-4 w-4 animate-spin" />
                  ) : (
                    <ArrowUp className="h-4 w-4" strokeWidth={2} aria-hidden="true" />
                  )}
                </button>
              </div>
            ) : (
              <NodeComposerVoiceSendControls
                dictating={dictating}
                onToggleDictation={toggleDictation}
                isBusy={isBusy}
                hasPrompt={
                  isSeparateMode
                    ? hasUpstreamAudioRef
                    : isMiniMaxMusic
                      ? Boolean(
                          localPrompt.trim() ||
                            (data.prompt ?? '').trim() ||
                            (!isInstrumental &&
                              (localLyrics.trim() ||
                                (typeof data.params?.lyrics === 'string' &&
                                  data.params.lyrics.trim()))) ||
                            isInstrumental,
                        )
                      : Boolean(localPrompt.trim() || (data.prompt ?? '').trim())
                }
                sendTitle={
                  isSeparateMode ? '开始音频分轨 (Enter)' : '生成音频 (Enter)'
                }
                onSend={() => void handleRunGenerate()}
                polishing={polishing}
                polishDisabled={
                  isSeparateMode || !(localPrompt.trim() || (data.prompt ?? '').trim())
                }
                onPolish={() => {
                  const raw = localPrompt.trim() || (data.prompt ?? '').trim();
                  if (!raw || isBusy || polishing || !canMutateNode) return;
                  const curStatus = useRuntimeStore.getState().providerStatus;
                  if (
                    curStatus.loaded &&
                    !isNodeModelProviderConfigured('audio', selectedModel, curStatus)
                  ) {
                    showToast(getMissingProviderHintForNodeModel('audio', selectedModel), 'info');
                    openSettingsModal(true, 'providers');
                    return;
                  }
                  setPolishing(true);
                  const effAudioTaskType = isSeparateMode
                    ? 'separate'
                    : isDubbingMode
                      ? 'dubbing'
                      : 'generate';
                  void polishNodePromptApi(
                    id,
                    raw,
                    'audio',
                    {
                      purpose,
                      format: effectiveAudioFormat,
                      audio_task_type: effAudioTaskType,
                      ...(isMiniMaxSpeech && emotion !== 'auto' ? { emotion } : {}),
                      ...(isMiniMaxMusic
                        ? {
                            is_instrumental: isInstrumental,
                            ...(localLyricsRef.current.trim()
                              ? { lyrics: localLyricsRef.current.trim() }
                              : {}),
                          }
                        : {}),
                    },
                    {
                      model: selectedModel,
                      audio_task_type: effAudioTaskType,
                    },
                  )
                    .then((res) => {
                      if (res.polished_prompt?.trim()) {
                        const polished = res.polished_prompt.trim();
                        setPrePolishPrompt(raw);
                        promptDirtyRef.current = false;
                        localPromptRef.current = polished;
                        setLocalPrompt(polished);
                        void updateNodeData(id, { prompt: polished });
                        showToast('已完成提示词专业润色，可点击「撤回」恢复原文', 'success');
                        requestAnimationFrame(() => promptInputRef.current?.focus());
                      }
                    })
                    .catch((err) => {
                      showToast(err instanceof Error ? err.message : '提示词润色失败', 'warning');
                    })
                    .finally(() => {
                      setPolishing(false);
                    });
                }}
                canUndoPolish={prePolishPrompt !== null && localPrompt !== prePolishPrompt}
                onUndoPolish={() => {
                  if (prePolishPrompt === null) return;
                  promptDirtyRef.current = false;
                  localPromptRef.current = prePolishPrompt;
                  setLocalPrompt(prePolishPrompt);
                  void updateNodeData(id, { prompt: prePolishPrompt });
                  setPrePolishPrompt(null);
                  requestAnimationFrame(() => promptInputRef.current?.focus());
                }}
              />
            )}
          </div>
        </div>
      </NodeToolbar>
      )}

      {ctxMenuPortal}
    </div>
  );
}

export const AudioMediaNode = memo(AudioMediaNodeComponent);
