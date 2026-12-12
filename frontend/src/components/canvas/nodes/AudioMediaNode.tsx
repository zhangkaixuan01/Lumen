import {
  type DragEvent,
  type MouseEvent as ReactMouseEvent,
  type PointerEvent as ReactPointerEvent,
  memo,
  useEffect,
  useRef,
  useState,
} from 'react';
import { NodeToolbar, Position, useStore, type NodeProps } from '@xyflow/react';
import {
  Activity,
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
  Upload,
  Volume2,
  VolumeX,
} from 'lucide-react';
import {
  executeNodeDirect,
  polishNodePromptApi,
  saveNodeToAssetsApi,
  uploadAssetFile,
} from '@/api';
import { resolveActiveCanvasUploadSpace } from '@/lib/canvasUpload';
import {
  NodeRefPickOverlay,
  useNodeRefPickState,
} from '@/components/canvas/nodes/NodeRefPickOverlay';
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
import { useNodeMention } from '@/components/canvas/nodes/shared/useNodeMention';
import { AtMentionMenu } from '@/components/common/AtMentionMenu';
import { Badge, SegmentedControl, Slider, Switch } from '@/components/ui';
import {
  AUDIO_DIALOGUE_ENHANCEMENT_OPTIONS,
  AUDIO_DUBBING_LANGUAGES,
  AUDIO_FORMAT_OPTIONS,
  AUDIO_MODELS,
  AUDIO_PURPOSE_OPTIONS,
  AUDIO_VOICE_OPTIONS,
  isSeedAudio15Model,
  resolveCanonicalNodeModel,
  type AudioDialogueEnhancement,
  type AudioFormat,
  type AudioPurpose,
} from '@/config/models';
import { useEscapeLayer } from '@/hooks/useEscapeLayer';
import { usePresence } from '@/hooks/usePresence';
import { MAX_AUDIO_REFS_FOR_AUDIO_CLONE } from '@/lib/connectionValidator';
import { useI18n } from '@/lib/i18n';
import { LAYERS } from '@/lib/layers';
import { validateMediaUploadFile } from '@/lib/mediaTools';
import { useCanvasStore } from '@/store/useCanvasStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import type { LumenMediaNode, NodeModality, PinColor } from '@/types/canvas';

export type { AudioFormat, AudioPurpose };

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
  if (!Number.isFinite(rawSec) || rawSec < 0) return '00:00';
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

function resolveAudioPurposeFromParams(
  params?: Record<string, unknown>,
  model?: unknown,
): AudioPurpose {
  const is15 = isSeedAudio15Model(resolveCanonicalNodeModel('audio', model));
  const rawPurpose = String(params?.purpose ?? '').trim().toLowerCase();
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
      if (isSeparateToken(rawPurpose)) {
        return 'separate';
      }
      if (isDubbingToken(rawPurpose)) {
        return 'dubbing';
      }
      const rawDub = params?.dubbing_config;
      if (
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
  if (AUDIO_PURPOSE_OPTIONS.some((p) => p.id === rawPurpose)) {
    const resolved = rawPurpose as AudioPurpose;
    if (resolved === 'dubbing' || resolved === 'separate') {
      return 'voice';
    }
    return resolved;
  }
  return is15 ? 'voice' : 'music';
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

function validateCustomAudioVoiceId(raw: string): { valid: boolean; error?: string } {
  const trimmed = raw.trim();
  if (!trimmed) return { valid: false };
  if (/\s/.test(trimmed)) {
    return { valid: false, error: '音色 ID 不能包含空格或空白字符' };
  }
  const match = /^(speaker|file):\/\/(.+)$/.exec(trimmed);
  if (!match || !match[2].trim()) {
    return { valid: false, error: '必须以 speaker:// 或 file:// 开头且包含非空 ID' };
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
        el.src = '';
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

function AudioMediaNodeComponent({ id, data, selected, dragging }: NodeProps<LumenMediaNode>) {
  const isLowDetail = useStore(isLowDetailSelector);
  const isSingleSelected = useIsSingleSelected(selected);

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

  const updateNodeData = useCanvasStore((s) => s.updateNodeData);
  const { t } = useI18n();

  // Custom player state
  const [isPlaying, setIsPlaying] = useState(false);
  const [currentTime, setCurrentTime] = useState(0);
  const [duration, setDuration] = useState<number>(() => Number(data.output?.duration ?? 0) || 0);
  const [isMuted, setIsMuted] = useState(false);
  const [playbackRate, setPlaybackRate] = useState<1 | 1.5 | 2>(1);

  // Composer state
  const [localPrompt, setLocalPrompt] = useState(data.prompt ?? '');
  const [polishing, setPolishing] = useState(false);
  const [prePolishPrompt, setPrePolishPrompt] = useState<string | null>(null);

  useEffect(() => {
    return () => {
      if (useRuntimeStore.getState().localEditingNodeId === id) {
        useRuntimeStore.getState().setLocalEditingNodeId(null);
      }
    };
  }, [id]);

  const [promptExpanded, setPromptExpanded] = useState(false);
  const [selectedModel, setSelectedModel] = useState(() =>
    resolveCanonicalNodeModel('audio', data.model),
  );
  const [purpose, setPurpose] = useState<AudioPurpose>(() =>
    resolveAudioPurposeFromParams(data.params, data.model),
  );
  const [voiceId, setVoiceId] = useState<string>(() => resolveAudioVoiceFromParams(data.params));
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
  const [includeVideo, setIncludeVideo] = useState<boolean>(
    data.params?.include_video !== undefined ? Boolean(data.params.include_video) : true,
  );

  // Popovers & menus
  const [modelMenuOpen, setModelMenuOpen] = useState(false);
  const [purposeMenuOpen, setPurposeMenuOpen] = useState(false);
  const [voiceMenuOpen, setVoiceMenuOpen] = useState(false);
  const [customVoiceInput, setCustomVoiceInput] = useState('');
  const [langMenuOpen, setLangMenuOpen] = useState(false);
  const [settingsMenuOpen, setSettingsMenuOpen] = useState(false);
  const [pinMenuOpen, setPinMenuOpen] = useState(false);
  const [versionMenuOpen, setVersionMenuOpen] = useState(false);
  const [ctxMenuPos, setCtxMenuPos] = useState<{ x: number; y: number } | null>(null);
  const [savedFlag, setSavedFlag] = useState(false);
  const [isDragOver, setIsDragOver] = useState(false);

  const nodeRootRef = useRef<HTMLDivElement | null>(null);
  const ctxMenuRef = useRef<HTMLDivElement | null>(null);
  const promptInputRef = useRef<HTMLTextAreaElement | null>(null);
  const fileUploadInputRef = useRef<HTMLInputElement | null>(null);
  const audioElRef = useRef<HTMLAudioElement | null>(null);
  const waveformRef = useRef<HTMLDivElement | null>(null);
  const probingDurationRef = useRef(false);
  const isScrubbingRef = useRef(false);
  const preservedDubbingCfgRef = useRef<Record<string, unknown> | null>(
    data.params?.dubbing_config &&
      typeof data.params.dubbing_config === 'object' &&
      !Array.isArray(data.params.dubbing_config)
      ? { ...(data.params.dubbing_config as Record<string, unknown>) }
      : null,
  );

  const isAudio15 = isSeedAudio15Model(selectedModel);
  const isSeparateMode = isAudio15 && purpose === 'separate';
  const isDubbingMode = isAudio15 && purpose === 'dubbing';
  const activeAudioLeftItems = isSeparateMode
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
    setLocalPrompt,
    promptInputRef,
    allowedModalities: allowedAudioRefModalities,
  });

  const { dictating, toggleDictation, stopDictation } = useNodeSpeechDictation({
    getCurrentPrompt: () => localPrompt,
    onTranscript: setLocalPrompt,
    focusElement: () => promptInputRef.current?.focus(),
  });

  // Reset player state ONLY when audioUrl changes
  useEffect(() => {
    probingDurationRef.current = false;
    isScrubbingRef.current = false;
    setIsPlaying(false);
    setCurrentTime(0);
    setPlaybackRate(1);
    setDuration(Number(data.output?.duration ?? 0) || 0);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [audioUrl]);

  // Fill duration from metadata output only when not yet measured
  useEffect(() => {
    const metaDur = Number(data.output?.duration ?? 0) || 0;
    if (metaDur > 0) {
      setDuration((prev) => (prev <= 0 ? metaDur : prev));
    }
  }, [data.output?.duration]);

  useEffect(() => {
    if (document.activeElement !== promptInputRef.current) {
      setLocalPrompt(data.prompt ?? '');
    }
  }, [data.prompt]);

  useEffect(() => {
    setSelectedModel(resolveCanonicalNodeModel('audio', data.model));
  }, [data.model]);

  useEffect(() => {
    setPurpose(resolveAudioPurposeFromParams(data.params, data.model));
    setVoiceId(resolveAudioVoiceFromParams(data.params));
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
    }
  }, [data.params, data.model]);

  useEffect(() => {
    if (!isSingleSelected || data.locked || lockedByAgent) {
      setModelMenuOpen(false);
      setPurposeMenuOpen(false);
      setVoiceMenuOpen(false);
      setLangMenuOpen(false);
      setSettingsMenuOpen(false);
      setAtMatch(null);
      setPinMenuOpen(false);
    }
  }, [isSingleSelected, data.locked, lockedByAgent, setAtMatch]);

  const anyMenuOpen =
    modelMenuOpen ||
    purposeMenuOpen ||
    voiceMenuOpen ||
    langMenuOpen ||
    settingsMenuOpen ||
    Boolean(atMatch && mentionCandidates.length > 0) ||
    pinMenuOpen ||
    versionMenuOpen ||
    leftBranchOpen ||
    rightBranchOpen ||
    Boolean(ctxMenuPos);

  useEscapeLayer(
    anyMenuOpen,
    () => {
      setModelMenuOpen(false);
      setPurposeMenuOpen(false);
      setVoiceMenuOpen(false);
      setLangMenuOpen(false);
      setSettingsMenuOpen(false);
      setAtMatch(null);
      setPinMenuOpen(false);
      setVersionMenuOpen(false);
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
      const popEl = target.closest?.('[data-lumen-popover]') as HTMLElement | null;
      const insideKey = popEl?.getAttribute('data-lumen-popover') ?? null;
      const popNode = popEl?.getAttribute('data-lumen-popover-node');
      const sameNodeBranch = !popNode || popNode === id;
      if (insideKey !== 'model') setModelMenuOpen(false);
      if (insideKey !== 'purpose') setPurposeMenuOpen(false);
      if (insideKey !== 'voice') setVoiceMenuOpen(false);
      if (insideKey !== 'lang') setLangMenuOpen(false);
      if (insideKey !== 'audio-settings') setSettingsMenuOpen(false);
      if (insideKey !== 'at-ref') setAtMatch(null);
      if (insideKey !== 'pin') setPinMenuOpen(false);
      if (insideKey !== 'version') setVersionMenuOpen(false);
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

  useEffect(() => {
    if (!canEditAudioDictation || isLowDetail) {
      stopDictation({ discardPending: true });
    }
  }, [canEditAudioDictation, isLowDetail, stopDictation]);

  const activeModelMeta =
    AUDIO_MODELS.find((m) => m.id === selectedModel) ??
    (isAudio15 ? AUDIO_MODELS[1] : AUDIO_MODELS[0]);
  const availablePurposeOptions = isAudio15
    ? AUDIO_PURPOSE_OPTIONS
    : AUDIO_PURPOSE_OPTIONS.filter((opt) => !opt.onlySeedAudio15);
  const activePurposeMeta =
    availablePurposeOptions.find((p) => p.id === purpose) ?? availablePurposeOptions[0];
  const ActivePurposeIcon = activePurposeMeta.Icon;
  const activeLangMeta =
    AUDIO_DUBBING_LANGUAGES.find((l) => l.code === targetLanguage) ?? AUDIO_DUBBING_LANGUAGES[0];

  const activeVoiceMeta = AUDIO_VOICE_OPTIONS.find((v) => v.id === voiceId);
  const activeVoiceLabel = activeVoiceMeta
    ? activeVoiceMeta.id === 'auto'
      ? '自动音色'
      : activeVoiceMeta.label
    : voiceId;

  const rawOutRec = (data.output ?? {}) as Record<string, unknown>;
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

  // Live incoming media presence selector (remains accurate even when node is unselected)
  const incomingMediaFlags = useCanvasStore((s) => {
    let hasImg = false;
    let hasVid = false;
    let hasAud = false;
    const edges = s.edges;
    const nodes = s.nodes;
    for (let i = 0; i < edges.length; i += 1) {
      const e = edges[i];
      if (e.target !== id) continue;
      for (let j = 0; j < nodes.length; j += 1) {
        const n = nodes[j];
        if (n.id === e.source) {
          if (n.type === 'mediaNode') {
            if (n.data.modality === 'image') hasImg = true;
            else if (n.data.modality === 'video') hasVid = true;
            else if (n.data.modality === 'audio') hasAud = true;
          }
          break;
        }
      }
      if (hasImg && hasVid && hasAud) break;
    }
    return (hasImg ? 4 : 0) + (hasVid ? 2 : 0) + (hasAud ? 1 : 0);
  });
  const hasUpstreamImageRef = (incomingMediaFlags & 4) !== 0;
  const hasUpstreamVideoRef = (incomingMediaFlags & 2) !== 0;
  const hasUpstreamAudioRef = (incomingMediaFlags & 1) !== 0;
  const isSpeedLockedByVideo = isAudio15 && hasUpstreamVideoRef && includeVideo;
  const isVoiceLockedByImage = isAudio15 && hasUpstreamImageRef && !isSeparateMode && !isDubbingMode;

  useEffect(() => {
    if (isVoiceLockedByImage && voiceMenuOpen) {
      setVoiceMenuOpen(false);
    }
  }, [isVoiceLockedByImage, voiceMenuOpen]);

  const upstreamAudioMaxDurationSec = useCanvasStore((s) => {
    if (!isSeparateMode) return 0;
    let maxDur = 0;
    const edges = s.edges;
    const nodes = s.nodes;
    for (let i = 0; i < edges.length; i += 1) {
      const e = edges[i];
      if (e.target !== id) continue;
      for (let j = 0; j < nodes.length; j += 1) {
        const n = nodes[j];
        if (n.id === e.source) {
          if (n.type === 'mediaNode' && n.data.modality === 'audio') {
            const d = Number(n.data.output?.duration ?? n.data.params?.duration ?? 0);
            if (Number.isFinite(d) && d > maxDur) maxDur = d;
          }
          break;
        }
      }
    }
    return maxDur;
  });

  const isDefaultTuning =
    (isSpeedLockedByVideo || speedRatio === 1.0) &&
    pitch === 0 &&
    volumeRatio === 1.0 &&
    !subtitlesOn &&
    (!isDubbingMode || dialogueEnhancement === 'off');
  const tuningSummary = isSeparateMode
    ? audioFormat.toUpperCase()
    : isDubbingMode
      ? [
          dialogueEnhancement !== 'off' ? `人声增强:${dialogueEnhancement}` : '',
          includeVideo ? '含视频' : '',
          subtitlesOn ? '双语字幕' : '',
        ]
          .filter(Boolean)
          .join(' · ') || audioFormat.toUpperCase()
      : isDefaultTuning
        ? '自适应'
        : [
            !isSpeedLockedByVideo && speedRatio !== 1.0 ? `${speedRatio.toFixed(1)}x` : '',
            pitch !== 0 ? `音调${pitch > 0 ? '+' : ''}${pitch}` : '',
            subtitlesOn ? '字幕' : '',
          ]
            .filter(Boolean)
            .join(' · ') || audioFormat.toUpperCase();

  const rawSubtitleText =
    typeof (data.output as Record<string, unknown> | undefined)?.subtitle_text === 'string'
      ? String((data.output as Record<string, unknown>).subtitle_text).trim()
      : '';
  const transcriptPreview = (
    rawSubtitleText ||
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
    nextFormat?: AudioFormat;
    nextSpeed?: number;
    nextPitch?: number;
    nextVolume?: number;
    nextSubtitles?: boolean;
    nextLang?: string;
    nextEnh?: AudioDialogueEnhancement;
    nextIncludeVideo?: boolean;
    isRun?: boolean;
    liveHasVideoRef?: boolean;
    liveHasImageRef?: boolean;
  }): Record<string, unknown> => {
    const targetModel = opts.nextModel ?? selectedModel;
    const isNext15 = isSeedAudio15Model(targetModel);
    const rawNextPurpose = opts.nextPurpose ?? purpose;
    const effPurpose: AudioPurpose =
      !isNext15 && (rawNextPurpose === 'dubbing' || rawNextPurpose === 'separate')
        ? 'voice'
        : rawNextPurpose;
    const effTaskType: 'dubbing' | 'separate' | 'generate' =
      isNext15 && effPurpose === 'dubbing'
        ? 'dubbing'
        : isNext15 && effPurpose === 'separate'
          ? 'separate'
          : 'generate';
    const effVoice = opts.nextVoice ?? voiceId;
    const effFormat = opts.nextFormat ?? audioFormat;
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

    return nextParams;
  };

  const cleanupIncompatibleIncomingEdges = (
    nextIs15: boolean,
    nextPurpose: AudioPurpose,
    reasonKind: 'model' | 'purpose',
    targetLabel: string,
  ) => {
    const state = useCanvasStore.getState();
    const nodeById = new Map(state.nodes.map((n) => [n.id, n]));
    const incoming = state.edges.filter((e) => e.target === id);
    if (incoming.length === 0) return;

    const toRemoveIds: string[] = [];
    const removedKinds = new Set<string>();
    let keptAudCount = 0;
    let keptVidCount = 0;

    for (const edge of incoming) {
      const src = nodeById.get(edge.source);
      if (!src || src.type !== 'mediaNode') continue;
      const srcMod = src.data.modality;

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
      format: AudioFormat;
      speed_ratio: number;
      pitch: number;
      volume_ratio: number;
      subtitles: boolean;
      target_language: string;
      dialogue_enhancement: AudioDialogueEnhancement;
      include_video: boolean;
    }>,
  ) => {
    updateNodeData(id, {
      params: buildCleanAudioParams({
        base: data.params ?? {},
        nextPurpose: patch.purpose,
        nextVoice: patch.voice_id,
        nextFormat: patch.format,
        nextSpeed: patch.speed_ratio,
        nextPitch: patch.pitch,
        nextVolume: patch.volume_ratio,
        nextSubtitles: patch.subtitles,
        nextLang: patch.target_language,
        nextEnh: patch.dialogue_enhancement,
        nextIncludeVideo: patch.include_video,
      }),
    });
  };

  const handleTogglePinColor = (c: Exclude<PinColor, null>) => {
    const next = pinColors.includes(c)
      ? pinColors.filter((x) => x !== c)
      : [...pinColors, c];
    updateNodeData(id, { pinColors: next });
  };

  const handleTogglePlay = (e: ReactMouseEvent<HTMLButtonElement>) => {
    e.stopPropagation();
    const el = audioElRef.current;
    if (!el || !audioUrl) return;
    if (el.paused) {
      el.muted = isMuted;
      el.playbackRate = playbackRate;
      void el.play().catch(() => {
        setIsPlaying(false);
      });
    } else {
      el.pause();
    }
  };

  const seekWaveformAtClientX = (clientX: number) => {
    const box = waveformRef.current?.getBoundingClientRect();
    const el = audioElRef.current;
    if (!box || box.width <= 0 || !el) return;
    const r = Math.min(1, Math.max(0, (clientX - box.left) / box.width));
    const seekableEnd =
      el.seekable && el.seekable.length > 0 ? el.seekable.end(el.seekable.length - 1) : 0;
    const effDuration =
      Number.isFinite(el.duration) && el.duration > 0
        ? el.duration
        : Number.isFinite(seekableEnd) && seekableEnd > 0
          ? seekableEnd
          : duration > 0
            ? duration
            : 0;
    if (effDuration > 0) {
      const nextTime = r * effDuration;
      el.currentTime = nextTime;
      setCurrentTime(nextTime);
    }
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
    const nextMuted = !isMuted;
    setIsMuted(nextMuted);
    if (audioElRef.current) {
      audioElRef.current.muted = nextMuted;
    }
  };

  const handleCyclePlaybackRate = (e: ReactMouseEvent<HTMLButtonElement>) => {
    e.stopPropagation();
    const nextRate: 1 | 1.5 | 2 = playbackRate === 1 ? 1.5 : playbackRate === 1.5 ? 2 : 1;
    setPlaybackRate(nextRate);
    if (audioElRef.current) {
      audioElRef.current.playbackRate = nextRate;
    }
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
      const nextVer = versions.length + 1;
      const newVerItem = {
        version: nextVer,
        prompt: `本地上传: ${file.name}`,
        created_at: new Date().toISOString(),
        url: uploaded.url,
        mime_type: file.type || 'audio/mpeg',
        ...(probedDuration !== undefined ? { duration: probedDuration } : {}),
      };
      const nextOutput: Record<string, unknown> = {
        ...(data.output ?? {}),
        asset_id: uploaded.id,
        url: uploaded.url,
        mime_type: file.type || 'audio/mpeg',
        active_version: nextVer,
        versions: [...versions, newVerItem],
      };
      if (probedDuration !== undefined) {
        nextOutput.duration = probedDuration;
      } else {
        delete nextOutput.duration;
      }
      updateNodeData(id, {
        title:
          data.title && data.title !== 'Audio' && data.title !== '音频'
            ? data.title
            : file.name.slice(0, 32),
        params: {
          ...(data.params ?? {}),
          is_uploaded: true,
        },
        output: nextOutput as LumenMediaNode['data']['output'],
      });
      if (probedDuration !== undefined) {
        setDuration(probedDuration);
      }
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
    const a = document.createElement('a');
    a.href = audioUrl;
    a.download = `${data.title || 'audio'}_v${activeVersion || 1}.${ext}`;
    a.click();
  };

  const handleRunGenerate = async () => {
    if (!canEditActiveCanvas || data.locked || lockedByAgent || isBusy) return;
    stopDictation({ discardPending: true });

    const { edges, nodes } = useCanvasStore.getState();
    const nodeById = new Map(nodes.map((n) => [n.id, n]));
    let liveHasVideoRef = false;
    let liveHasAudioRef = false;
    let liveHasImageRef = false;
    for (const edge of edges) {
      if (edge.target !== id) continue;
      const src = nodeById.get(edge.source);
      if (src && src.type === 'mediaNode') {
        if (src.data.modality === 'video') liveHasVideoRef = true;
        else if (src.data.modality === 'audio') liveHasAudioRef = true;
        else if (src.data.modality === 'image') liveHasImageRef = true;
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

    const promptToRun = isDubbingMode ? '' : localPrompt.trim() || (data.prompt ?? '').trim();
    if (!isDubbingMode && !isSeparateMode && !promptToRun) return;

    const cleanParams = buildCleanAudioParams({
      base: data.params ?? {},
      isRun: true,
      liveHasVideoRef,
      liveHasImageRef,
    });
    setNodeRuntime(id, {
      status: 'generating',
      progress: 15,
      message: t.canvas.directGenerating,
    });
    try {
      await updateNodeData(id, {
        executionMode: 'manual',
        prompt: promptToRun,
        model: selectedModel,
        params: cleanParams,
      });
      await executeNodeDirect(id, promptToRun, selectedModel, cleanParams);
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

  const ctxMenuPortal = (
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
  );

  const shouldRenderLowDetail =
    isLowDetail &&
    !toolbarPresence.mounted &&
    !bottomComposerPresence.mounted &&
    !leftBranchOpen &&
    !rightBranchOpen;

  useEffect(() => {
    if (shouldRenderLowDetail) {
      setIsPlaying(false);
    }
  }, [shouldRenderLowDetail]);

  // Low-zoom LOD card
  if (shouldRenderLowDetail) {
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
        className={`lumen-node-card relative flex flex-col items-center justify-center rounded-[12px] border border-line bg-panel shadow-lm-sm ${
          refPick.isIneligible ? 'opacity-30 grayscale-[35%]' : ''
        }`}
      >
        <NodeFlowHandles />
        <NodeLowDetailHeader
          Icon={Music}
          modality="audio"
          title={data.title}
          defaultTitle="Audio"
        />
        <Music className="mb-2 h-6 w-6 text-fg-faint" strokeWidth={1.75} />
        <span className="max-w-[80%] truncate text-[12px] font-medium text-fg-muted">
          {data.title || 'Audio'}
        </span>
        <NodeRefPickOverlay state={refPick} />
        {ctxMenuPortal}
      </div>
    );
  }

  const playbackRatio = duration > 0 ? Math.min(1, Math.max(0, currentTime / duration)) : 0;
  const displayAudioFormatLabel = resolveAudioFormatExt(
    audioUrl,
    data.output?.mime_type,
    audioFormat,
  ).toUpperCase();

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

      {/* Top Action Bar (only mounted when audio content exists) */}
      <NodeToolbar
        isVisible={toolbarPresence.mounted && !dragging}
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
        progress={progress}
        status={status}
        versions={versions}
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
            isSeparateMode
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
            } else if (canEditActiveCanvas && !data.locked && !lockedByAgent && !isBusy) {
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
              <audio
                ref={audioElRef}
                src={audioUrl}
                preload="metadata"
                onLoadedMetadata={(e) => {
                  const el = e.currentTarget;
                  el.muted = isMuted;
                  el.playbackRate = playbackRate;
                  if (Number.isFinite(el.duration) && el.duration > 0) {
                    setDuration(el.duration);
                  } else if (el.duration === Infinity) {
                    if (el.seekable && el.seekable.length > 0) {
                      const end = el.seekable.end(el.seekable.length - 1);
                      if (Number.isFinite(end) && end > 0) setDuration(end);
                    }
                    if (!probingDurationRef.current) {
                      probingDurationRef.current = true;
                      el.currentTime = 1e101;
                    }
                  }
                }}
                onDurationChange={(e) => {
                  const el = e.currentTarget;
                  if (Number.isFinite(el.duration) && el.duration > 0) {
                    setDuration(el.duration);
                    if (probingDurationRef.current) {
                      probingDurationRef.current = false;
                      el.currentTime = 0;
                      setCurrentTime(0);
                    }
                  } else if (el.seekable && el.seekable.length > 0) {
                    const end = el.seekable.end(el.seekable.length - 1);
                    if (Number.isFinite(end) && end > 0) {
                      setDuration(end);
                    }
                  }
                }}
                onTimeUpdate={(e) => {
                  const el = e.currentTarget;
                  if (probingDurationRef.current) {
                    probingDurationRef.current = false;
                    if (Number.isFinite(el.duration) && el.duration > 0) {
                      setDuration(el.duration);
                    } else if (el.seekable && el.seekable.length > 0) {
                      const end = el.seekable.end(el.seekable.length - 1);
                      if (Number.isFinite(end) && end > 0) setDuration(end);
                    }
                    el.currentTime = 0;
                    setCurrentTime(0);
                    return;
                  }
                  const ct = el.currentTime || 0;
                  setCurrentTime(ct);
                  if (Number.isFinite(ct) && ct > 0) {
                    setDuration((d) => Math.max(d, ct));
                  }
                }}
                onPlay={() => setIsPlaying(true)}
                onPause={() => setIsPlaying(false)}
                onEnded={() => {
                  setIsPlaying(false);
                  setCurrentTime(0);
                }}
                className="hidden"
              />

              {/* Top Header & Subtitle Transcript Preview */}
              <div className="min-w-0 space-y-1">
                <div className="flex items-center justify-between gap-2">
                  <span className="truncate text-[12px] font-medium text-fg">
                    {data.title || 'Audio'}
                  </span>
                  <span className="shrink-0 text-[11px] font-medium text-fg-faint">
                    {activePurposeMeta.label} · {displayAudioFormatLabel}
                  </span>
                </div>
                {transcriptPreview ? (
                  <p className="line-clamp-2 text-[11px] leading-snug text-fg-muted">
                    {transcriptPreview}
                  </p>
                ) : (
                  <p className="truncate text-[11px] text-fg-faint">
                    {isUploadedAudio ? '本地音频素材' : activeModelMeta.label}
                  </p>
                )}
              </div>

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
                  aria-valuemax={Math.round(duration || 0)}
                  aria-valuenow={Math.round(currentTime)}
                  onPointerDown={handleWaveformPointerDown}
                  onPointerMove={handleWaveformPointerMove}
                  onPointerUp={handleWaveformPointerEnd}
                  onPointerCancel={handleWaveformPointerEnd}
                  onClick={(e) => e.stopPropagation()}
                  onKeyDown={(e) => {
                    const el = audioElRef.current;
                    if (!el) return;
                    if (e.key === ' ' || e.code === 'Space') {
                      e.preventDefault();
                      e.stopPropagation();
                      if (!audioUrl) return;
                      if (el.paused) {
                        el.muted = isMuted;
                        el.playbackRate = playbackRate;
                        void el.play().catch(() => setIsPlaying(false));
                      } else {
                        el.pause();
                      }
                      return;
                    }
                    const effDur =
                      Number.isFinite(el.duration) && el.duration > 0 ? el.duration : duration;
                    if (effDur <= 0) return;
                    if (e.key === 'ArrowRight') {
                      e.preventDefault();
                      e.stopPropagation();
                      const next = Math.min(effDur, el.currentTime + 2);
                      el.currentTime = next;
                      setCurrentTime(next);
                    } else if (e.key === 'ArrowLeft') {
                      e.preventDefault();
                      e.stopPropagation();
                      const next = Math.max(0, el.currentTime - 2);
                      el.currentTime = next;
                      setCurrentTime(next);
                    } else if (e.key === 'Home') {
                      e.preventDefault();
                      e.stopPropagation();
                      el.currentTime = 0;
                      setCurrentTime(0);
                    } else if (e.key === 'End') {
                      e.preventDefault();
                      e.stopPropagation();
                      el.currentTime = effDur;
                      setCurrentTime(effDur);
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
                          backgroundColor: isPlayed
                            ? 'var(--lm-mod-audio)'
                            : 'var(--lm-fg-faint)',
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
                  {formatAudioTime(currentTime)} / {formatAudioTime(duration)}
                </span>

                <div className="flex items-center gap-1">
                  {isBusy ? (
                    <span className="tabular-nums text-[11px] font-medium text-accent">
                      生成中 {Math.max(8, progress)}%
                    </span>
                  ) : (
                    <>
                      <button
                        type="button"
                        onPointerDown={(e) => e.stopPropagation()}
                        onClick={handleToggleMute}
                        title={isMuted ? '取消静音' : '静音'}
                        aria-label={isMuted ? '取消静音' : '静音'}
                        className={`nodrag flex h-6 w-6 items-center justify-center rounded-[6px] transition-colors cursor-pointer ${
                          isMuted
                            ? 'bg-control text-fg'
                            : 'text-fg-muted hover:bg-control hover:text-fg'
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

              {isBusy && (
                <div className="flex items-center gap-2 text-[11px] tabular-nums text-fg-muted">
                  <span className="max-w-[180px] truncate">
                    {runtime?.message || '正在合成音频...'}
                  </span>
                  <span className="shrink-0 font-medium text-accent">
                    {Math.max(8, progress)}%
                  </span>
                </div>
              )}
            </div>
          )}

          {status === 'failed' && !isBusy && (
            <div className="nodrag absolute inset-x-2.5 bottom-2.5 z-20 flex items-center justify-between gap-2 rounded-[8px] border border-danger/25 bg-elevated/95 px-2.5 py-1.5 text-[11px] text-danger shadow-lm-sm backdrop-blur-xs">
              <span className="truncate">{runtime?.message || data.output?.error || '生成失败'}</span>
              {canMutateNode && (
                <button
                  type="button"
                  onClick={(e) => {
                    e.stopPropagation();
                    void handleRunGenerate();
                  }}
                  className="inline-flex shrink-0 items-center gap-1 font-medium text-fg hover:underline cursor-pointer"
                >
                  <RefreshCw className="h-3 w-3" strokeWidth={1.75} />
                  <span>重试</span>
                </button>
              )}
            </div>
          )}
        </div>
      </div>

      {/* Bottom Parameter Console */}
      <NodeToolbar
        isVisible={bottomComposerPresence.mounted && !dragging}
        position={Position.Bottom}
        align="center"
        offset={14}
        style={{ zIndex: 1020 }}
        className="lumen-node-hover-ui nodrag nopan nowheel"
      >
        <div
          onPointerDown={(e) => e.stopPropagation()}
          onClick={(e) => e.stopPropagation()}
          className={`flex w-[min(520px,calc(var(--lumen-stage-w,100vw)-88px))] flex-col justify-between rounded-[12px] border border-line-strong bg-elevated p-3 text-fg shadow-lm-lg transition-[opacity,translate] ${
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
                setLangMenuOpen(false);
                setSettingsMenuOpen(false);
                startRefPickSession({
                  targetNodeId: id,
                  targetTitle: data.title || 'Audio',
                  allowedModalities: allowedAudioRefModalities,
                  initialSelectedIds: upstreamRefs
                    .filter((u) => allowedAudioRefModalities.includes(u.modality))
                    .map((u) => u.nodeId),
                });
              }}
              addButtonTitle={
                isSeparateMode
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
                rows={promptExpanded ? 10 : 3}
                readOnly={isDubbingMode}
                placeholder={
                  isDubbingMode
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

            {isAudio15 && purpose === 'music' && (
              <div className="mb-2 rounded-[7px] border border-line bg-control/60 px-2.5 py-1 text-[11px] leading-snug text-fg-faint">
                Seed Audio 1.5 支持最长 6 分钟纯器乐配乐（不支持人声歌唱）与纯环境音效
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
                    className="lumen-anim-popover-up-left absolute bottom-full left-0 mb-1.5 w-[264px] rounded-[12px] border border-line-strong bg-elevated p-1.5 shadow-lm-lg"
                  >
                    {AUDIO_MODELS.map((m) => {
                      const isSel = m.id === selectedModel;
                      return (
                        <button
                          key={m.id}
                          type="button"
                          onClick={() => {
                            const nextIs15 = isSeedAudio15Model(m.id);
                            const nextPurpose: AudioPurpose =
                              !nextIs15 && (purpose === 'separate' || purpose === 'dubbing')
                                ? 'voice'
                                : purpose;
                            const nextVoice =
                              !nextIs15 &&
                              (voiceId.startsWith('speaker://') || voiceId.startsWith('file://'))
                                ? 'auto'
                                : undefined;
                            setSelectedModel(m.id);
                            setModelMenuOpen(false);
                            if (nextPurpose !== purpose) {
                              setPurpose(nextPurpose);
                            }
                            if (nextVoice) {
                              setVoiceId(nextVoice);
                              setCustomVoiceInput('');
                            }
                            if (!nextIs15) {
                              setLangMenuOpen(false);
                              cleanupIncompatibleIncomingEdges(false, nextPurpose, 'model', m.label);
                            }
                            const nextParams = buildCleanAudioParams({
                              base: data.params ?? {},
                              nextModel: m.id,
                              nextPurpose,
                              ...(nextVoice ? { nextVoice } : {}),
                            });
                            updateNodeData(id, {
                              model: m.id,
                              params: nextParams,
                            });
                          }}
                          className={`flex w-full items-center justify-between gap-2 rounded-[8px] px-2.5 py-2 text-left transition-colors cursor-pointer ${
                            isSel ? 'bg-control' : 'hover:bg-hover'
                          }`}
                        >
                          <div className="min-w-0 flex-1">
                            <div className="flex items-center gap-2 text-[13px] font-medium text-fg">
                              <Activity
                                className="h-3.5 w-3.5 shrink-0 text-mod-audio"
                                strokeWidth={1.75}
                              />
                              <span className="truncate">{m.label}</span>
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

              {/* Purpose Selector (音乐 / 语音 / 音效 + 1.5 分轨 / 视频翻配) */}
              <div data-lumen-popover="purpose" className="relative">
                <button
                  type="button"
                  onClick={() => {
                    setPurposeMenuOpen((v) => !v);
                    setModelMenuOpen(false);
                    setVoiceMenuOpen(false);
                    setLangMenuOpen(false);
                    setSettingsMenuOpen(false);
                  }}
                  title="切换音频任务类型"
                  className={`inline-flex h-[26px] items-center gap-1.5 rounded-[6px] border px-2.5 text-[12px] font-medium transition-colors cursor-pointer ${
                    purposeMenuOpen
                      ? 'border-accent/40 bg-accent-soft text-accent'
                      : 'border-line bg-control text-fg-muted hover:border-line-strong hover:text-fg'
                  }`}
                >
                  <ActivePurposeIcon className="h-3.5 w-3.5 shrink-0" strokeWidth={1.75} />
                  <span>{activePurposeMeta.label}</span>
                </button>

                {purposeMenuOpen && (
                  <div
                    style={{ zIndex: LAYERS.INLINE_POPOVER }}
                    className="lumen-anim-popover-up-left absolute bottom-full left-0 mb-1.5 w-[240px] rounded-[12px] border border-line-strong bg-elevated p-1.5 shadow-lm-lg"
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
                            setPurpose(opt.id);
                            setPurposeMenuOpen(false);
                            cleanupIncompatibleIncomingEdges(isAudio15, opt.id, 'purpose', opt.label);
                            syncAudioParams({ purpose: opt.id });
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
                      className="lumen-anim-popover-up-left nodrag nopan absolute bottom-full left-0 mb-1.5 max-h-[240px] w-[224px] overflow-y-auto overscroll-contain rounded-[12px] border border-line-strong bg-elevated p-1.5 shadow-lm-lg"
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

              {/* Voice Preset Selector */}
              {purpose === 'voice' && (
                <div data-lumen-popover="voice" className="relative">
                  <button
                    type="button"
                    disabled={isVoiceLockedByImage}
                    onClick={() => {
                      if (isVoiceLockedByImage) return;
                      setVoiceMenuOpen((v) => {
                        const nextOpen = !v;
                        if (nextOpen) {
                          setCustomVoiceInput(
                            AUDIO_VOICE_OPTIONS.some((o) => o.id === voiceId) ? '' : voiceId,
                          );
                        }
                        return nextOpen;
                      });
                      setModelMenuOpen(false);
                      setPurposeMenuOpen(false);
                      setLangMenuOpen(false);
                      setSettingsMenuOpen(false);
                    }}
                    title={
                      isVoiceLockedByImage
                        ? '已接入参考人物图（TI2A 模式），音色由画面自动匹配；如需手动选音色请先断开参考图'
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
                    <span className="max-w-[92px] truncate">
                      {isVoiceLockedByImage ? '参考图匹配' : activeVoiceLabel}
                    </span>
                  </button>

                  {voiceMenuOpen && !isVoiceLockedByImage && (
                    <div
                      style={{ zIndex: LAYERS.INLINE_POPOVER }}
                      className="lumen-anim-popover-up-left absolute bottom-full left-0 mb-1.5 w-[264px] rounded-[12px] border border-line-strong bg-elevated p-1.5 shadow-lm-lg"
                    >
                      {AUDIO_VOICE_OPTIONS.map((vOpt) => {
                        const isSel = vOpt.id === voiceId;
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
                          const customVoiceCheck = validateCustomAudioVoiceId(customVoiceInput);
                          const showCustomVoiceError =
                            customVoiceInput.trim().length > 0 && !customVoiceCheck.valid;
                          return (
                            <div className="mt-1.5 border-t border-line px-1.5 pt-2 pb-1">
                              <div className="mb-1 text-[10px] font-medium text-fg-faint">
                                自定义音色 ID（支持 speaker:// 或 file://）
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
                                      if (!validateCustomAudioVoiceId(trimmed).valid) return;
                                      setVoiceId(trimmed);
                                      setVoiceMenuOpen(false);
                                      syncAudioParams({ voice_id: trimmed });
                                    }
                                  }}
                                  placeholder="speaker://... 或 file://<FILE_ID>"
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
                                    if (!validateCustomAudioVoiceId(trimmed).valid) return;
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
                    </div>
                  )}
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
                    className="lumen-anim-popover-up-left nodrag nopan absolute bottom-full left-0 mb-1.5 max-h-[min(360px,calc(var(--lumen-stage-h,100vh)-180px))] w-[268px] max-w-[calc(var(--lumen-stage-w,100vw)-112px)] space-y-3 overflow-y-auto overscroll-contain rounded-[12px] border border-line-strong bg-elevated p-3.5 shadow-lm-lg"
                  >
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
                        value={audioFormat}
                        onChange={(val) => {
                          setAudioFormat(val);
                          syncAudioParams({ format: val });
                        }}
                        options={AUDIO_FORMAT_OPTIONS.map((f) => ({
                          value: f.id,
                          label: f.label,
                        }))}
                      />
                    </div>

                    {!isSeparateMode && !isDubbingMode && (
                      <div className="space-y-2.5">
                        <div className={`space-y-1 ${isSpeedLockedByVideo ? 'opacity-60' : ''}`}>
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
                          {isSpeedLockedByVideo && (
                            <p className="text-[11px] leading-snug text-fg-faint">
                              同步输出视频时语速自动锁定原速
                            </p>
                          )}
                        </div>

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
                      </div>
                    )}

                    {isDubbingMode && (
                      <div>
                        <div className="mb-1.5 text-[11px] font-medium text-fg-faint">
                          人声增强（压低背景音，免费）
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
                    : Boolean(localPrompt.trim() || (data.prompt ?? '').trim())
                }
                sendTitle={
                  isSeparateMode ? '开始音频分轨 (Enter)' : '生成音频 (Enter)'
                }
                onSend={() => void handleRunGenerate()}
                polishing={polishing}
                onPolish={() => {
                  const raw = localPrompt.trim() || (data.prompt ?? '').trim();
                  if (!raw || isBusy || polishing || !canMutateNode) return;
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
                      format: audioFormat,
                      audio_task_type: effAudioTaskType,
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
                        setLocalPrompt(polished);
                        void updateNodeData(id, { prompt: polished });
                        showToast('已扩写润色音频提示词，可点击「撤回」恢复原文', 'success');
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

      {ctxMenuPortal}
    </div>
  );
}

export const AudioMediaNode = memo(AudioMediaNodeComponent);
