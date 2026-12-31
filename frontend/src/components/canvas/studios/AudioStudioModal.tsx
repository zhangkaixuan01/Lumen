import { useModalFocus } from '@/hooks/useDialogFocus';
import { mediaSoundRole, soundNames, type SoundRole } from '@/lib/mediaFacts';
import { ProcessedAudition } from './ProcessedAudition';
import { useStudioWaveform } from './useStudioWaveform';
import { isUploadedMedia } from '@/lib/mediaNodeRules';
import { studioSourceKey, StudioSourceNotice, useStudioSource } from './studioSource';
import { clipDuration, clipRange, clipSeconds, updateTail } from './clipRange';
import { syncClipResults } from '../nodes/shared/mediaResults';
import { type StudioOperation, markStudioResultDone, useStudioOperation } from './studioActions';
import { useEffect, useId, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import {
  AlertTriangle,
  AudioLines,
  Captions,
  Check,
  ChevronDown,
  ChevronUp,
  Gauge,
  Mic,
  Music,
  Pause,
  Play,
  Scissors,
  Sparkles,
  Volume2,
  X,
} from 'lucide-react';
import {
  enrollVoiceCloneApi,
  VoiceCloneOverwriteConfirmError,
  type VoiceCloneOverwriteInfo,
  type VoiceCloneRecord,
} from '@/api/voiceClones';
import {
  Badge,
  Button,
  IconButton,
  Input,
  SegmentedControl,
  type SegmentedOption,
  Slider,
  Switch,
  Textarea,
} from '@/components/ui';
import {
  AUDIO_MODELS,
  extractSpokenScriptForVerbatimTts,
  isVolcengineIcl20Model,
} from '@/config/models';
import { useEscapeLayer } from '@/hooks/useEscapeLayer';
import { usePresence } from '@/hooks/usePresence';
import {
  clipAudioNodeApi,
  type NodeAudioClipResponse,
} from '@/lib/api';
import { LAYERS } from '@/lib/layers';
import { useAudioPlaybackStore } from '@/store/useAudioPlaybackStore';
import { runWithoutTemporalHistory, useCanvasStore } from '@/store/useCanvasStore';
import { type AudioStudioTool, useRuntimeStore } from '@/store/useRuntimeStore';
import type { LumenMediaNode, LumenNode } from '@/types/canvas';

const EMPTY_NODES: LumenNode[] = [];

const AUDIO_TOOL_OPTIONS: SegmentedOption<AudioStudioTool>[] = [
  { value: 'trim', label: '裁剪与淡入淡出', icon: <Scissors className="h-3.5 w-3.5" /> },
  { value: 'subtitles', label: '提取 SRT 字幕节点', icon: <Captions className="h-3.5 w-3.5" /> },
];

const VOICE_CLONE_MODELS = AUDIO_MODELS.filter((m) => m.isVoiceClone);
const DEFAULT_VOICE_CLONE_MODEL =
  VOICE_CLONE_MODELS[0]?.id ?? 'dashscope:cosyvoice-v3-flash';

export function AudioStudioModal() {
  const beginOperation = useStudioOperation('audioStudioNodeId');
  const nodeId = useRuntimeStore((s) => s.audioStudioNodeId);
  const activeTool = useRuntimeStore((s) => s.audioStudioTool);
  const openAudioStudio = useRuntimeStore((s) => s.openAudioStudio);
  const setComposerBanner = useRuntimeStore((s) => s.setComposerBanner);
  const showToast = useRuntimeStore((s) => s.showToast);
  const pulseFlashingNodes = useRuntimeStore((s) => s.pulseFlashingNodes);
  const pulseHighlightNode = useRuntimeStore((s) => s.pulseHighlightNode);
  const requestViewportFocus = useRuntimeStore((s) => s.requestViewportFocus);

  const canEditActiveCanvas = useCanvasStore((s) => s.canEditActiveCanvas);
  const nodes = useCanvasStore((s) => (nodeId ? s.nodes : EMPTY_NODES));

  const audioRef = useRef<HTMLAudioElement | null>(null);
  const backdropPointerDownRef = useRef(false);
  const metadataLoadedNodeRef = useRef<string | null>(null);
  const previewStopAtRef = useRef<number | null>(null);
  const isScrubbingRef = useRef(false);

  const [busy, setBusy] = useState(false);

  // Tab 1: Trim & Fade & Gain & Loudness state
  const [audioDuration, setAudioDuration] = useState(15);
  const [playheadSec, setPlayheadSec] = useState(0);
  const [startSec, setStartSec] = useState(0);
  const [endSec, setEndSec] = useState(15);
  const [previewingSegment, setPreviewingSegment] = useState(false);
  const [fadeInSec, setFadeInSec] = useState(0);
  const [fadeOutSec, setFadeOutSec] = useState(0);
  const [volumeGainDb, setVolumeGainDb] = useState(0);
  const [normalizeLoudness, setNormalizeLoudness] = useState(false);
  const [speed, setSpeed] = useState(1.0);
  const [pitchSemitones, setPitchSemitones] = useState(0);
  const [outputPurpose, setOutputPurpose] = useState<SoundRole | ''>('');
  const [outputFormat, setOutputFormat] = useState<'wav' | 'mp3'>('wav');

  // Inline "选段复刻为我的音色" panel state
  const [clonePanelOpen, setClonePanelOpen] = useState(false);
  const [cloneName, setCloneName] = useState('');
  const [cloneModel, setCloneModel] = useState(DEFAULT_VOICE_CLONE_MODEL);
  const [cloneSpeakerId, setCloneSpeakerId] = useState('');
  const [cloneOverwriteInfo, setCloneOverwriteInfo] = useState<VoiceCloneOverwriteInfo | null>(
    null,
  );
  const [enrollingClone, setEnrollingClone] = useState(false);
  const [cloneError, setCloneError] = useState('');
  const [lastEnrolledClone, setLastEnrolledClone] = useState<VoiceCloneRecord | null>(null);

  // Tab 2: Extract SRT Subtitles state
  const [textHint, setTextHint] = useState('');
  const initialTranscript = useRef('');
  const displayedTranscript = useRef('');
  const [subtitleError, setSubtitleError] = useState('');

  const node = nodes.find(
    (n): n is LumenMediaNode =>
      n.id === nodeId && n.type === 'mediaNode' && n.data.modality === 'audio',
  );
  const audioUrl = node?.data.output?.url || '';
  const open = Boolean(node && audioUrl);
  const presence = usePresence(open, 200);
  const modal = useModalFocus(open);
  const panelId = useId();
  const source = useStudioSource(open ? node : undefined);
  const waveform = useStudioWaveform(open ? audioUrl : '', source.key);

  const lastNodeRef = useRef<LumenMediaNode | null>(null);
  const lastUrlRef = useRef('');
  if (node && audioUrl) {
    lastNodeRef.current = node;
    lastUrlRef.current = audioUrl;
  }

  useEscapeLayer(
    open,
    () => {
      if (!busy && !enrollingClone) openAudioStudio(null);
      return true;
    },
    LAYERS.STUDIO,
  );

  // Register soft-lock editing presence while open
  useEffect(() => {
    if (!open || !nodeId || !canEditActiveCanvas) return;
    useRuntimeStore.getState().setLocalEditingNodeId(nodeId);
    return () => {
      if (useRuntimeStore.getState().localEditingNodeId === nodeId) {
        useRuntimeStore.getState().setLocalEditingNodeId(null);
      }
    };
  }, [open, nodeId, canEditActiveCanvas]);

  // Reset form state when opening a new audio node
  useEffect(() => {
    if (!open || !nodeId) {
      backdropPointerDownRef.current = false;
      previewStopAtRef.current = null;
      setPreviewingSegment(false);
      return;
    }
    useAudioPlaybackStore.getState().stop();
    backdropPointerDownRef.current = false;
    metadataLoadedNodeRef.current = null;
    previewStopAtRef.current = null;
    const curNode = useCanvasStore
      .getState()
      .nodes.find(
        (n): n is LumenMediaNode =>
          n.id === nodeId && n.type === 'mediaNode' && n.data.modality === 'audio',
      );
    const fallbackDur = clipDuration(
      Number(curNode?.data.output?.duration ?? curNode?.data.params?.duration), 12,
    );
    setBusy(false);
    setAudioDuration(fallbackDur);
    setPlayheadSec(0);
    setStartSec(0);
    setEndSec(fallbackDur);
    setPreviewingSegment(false);
    setFadeInSec(0);
    setFadeOutSec(0);
    setVolumeGainDb(0);
    setNormalizeLoudness(false);
    setSpeed(1.0);
    setPitchSemitones(0);
    setOutputPurpose('');
    setOutputFormat(curNode?.data.params?.format === 'mp3' ? 'mp3' : 'wav');
    const rawOut = curNode?.data.output as
      | (NonNullable<LumenMediaNode['data']['output']> & {
          audio_clip_processed?: boolean;
          subtitle_error?: unknown;
          subtitle_text?: unknown;
          subtitle_srt?: unknown;
          subtitle_source_srt?: unknown;
          subtitle?: unknown;
        })
      | undefined;
    const sourcePrompt = curNode && !isUploadedMedia(curNode.data) ? curNode.data.prompt || '' : '';
    const usablePrompt = rawOut?.audio_clip_processed ||
      (sourcePrompt === curNode?.data.title && sourcePrompt.includes('音频精修')) ? '' : sourcePrompt;
    const rawHint =
      (typeof rawOut?.subtitle_text === 'string' && rawOut.subtitle_text.trim()) ||
      rawOut?.transcript ||
      rawOut?.text ||
      usablePrompt;
    // Leave untouched transcripts to the server so native timing and bilingual
    // tracks take precedence. A supplied hint explicitly overrides those tracks.
    const displayedHint = extractSpokenScriptForVerbatimTts(String(rawHint)).text;
    const hasNativeTrack = rawOut?.subtitle_srt || rawOut?.subtitle_source_srt || rawOut?.subtitle;
    const preserveEdits = source.changed && textHint !== displayedTranscript.current;
    displayedTranscript.current = displayedHint;
    initialTranscript.current = hasNativeTrack
      ? displayedHint.trim()
      : String(rawOut?.transcript || rawOut?.text || usablePrompt).trim();
    if (!preserveEdits) setTextHint(displayedHint);
    setSubtitleError(typeof rawOut?.subtitle_error === 'string' ? rawOut.subtitle_error : '');
    setClonePanelOpen(false);
    setCloneName((curNode?.data.title || '自定义音色').slice(0, 32));
    setCloneModel(DEFAULT_VOICE_CLONE_MODEL);
    setCloneSpeakerId('');
    setCloneOverwriteInfo(null);
    setEnrollingClone(false);
    setCloneError('');
    setLastEnrolledClone(null);
  }, [open, nodeId, source.key]);

  useEffect(() => {
    const el = audioRef.current;
    if (!el) return;
    try {
      el.playbackRate = Math.min(2.0, Math.max(0.5, speed));
    } catch {
      // ignore playbackRate assignment errors before metadata loads
    }
  }, [speed, open, nodeId, source.key]);

  useEffect(() => {
    const el = audioRef.current;
    return () => {
      if (el && !el.paused) el.pause();
    };
  }, [open, nodeId, source.key]);

  const activeNode = node ?? lastNodeRef.current;
  const activeAudioUrl = audioUrl || lastUrlRef.current;

  if (!presence.mounted || !activeNode || !activeAudioUrl || typeof document === 'undefined') {
    return null;
  }

  const transcriptReference = (activeNode.data.output as { transcript_reference?: unknown } | undefined)?.transcript_reference;
  const guardWritable = (): boolean => {
    if (!useCanvasStore.getState().canEditActiveCanvas) {
      showToast('当前画布为只读浏览模式，无法修改或生成节点', 'warning');
      return false;
    }
    return true;
  };

  const handleWaveformClickSeek = (clientX: number, containerEl: HTMLElement) => {
    const el = audioRef.current;
    if (!el || audioDuration <= 0) return;
    const rect = containerEl.getBoundingClientRect();
    if (rect.width <= 0) return;
    const ratio = Math.max(0, Math.min(1, (clientX - rect.left) / rect.width));
    const targetSec = Number((ratio * audioDuration).toFixed(2));
    setPlayheadSec(targetSec);
    try {
      el.currentTime = targetSec;
    } catch {
      // ignore unbuffered seek error
    }
  };

  const handlePreviewSegment = () => {
    const el = audioRef.current;
    if (!el) return;
    if (previewingSegment) {
      previewStopAtRef.current = null;
      el.pause();
      setPreviewingSegment(false);
      return;
    }
    const safeStart = Math.max(0, Math.min(startSec, Math.max(0, audioDuration - 0.1)));
    const safeEnd = Math.max(safeStart + 0.2, Math.min(endSec, audioDuration));
    previewStopAtRef.current = safeEnd;
    setPreviewingSegment(true);
    try {
      el.currentTime = safeStart;
      setPlayheadSec(safeStart);
    } catch {
      // ignore unbuffered seek error
    }
    void el.play().catch(() => {
      previewStopAtRef.current = null;
      setPreviewingSegment(false);
    });
  };

  const finalizeAudioClipSuccess = async (
    op: StudioOperation,
    res: NodeAudioClipResponse,
    toastText: string,
  ) => {
    const createdId = res.node_id;
    if (!await syncClipResults(op, createdId ? [createdId] : [])) return;
    if (createdId) markStudioResultDone(createdId);

    openAudioStudio(null);

    if (createdId) {
      runWithoutTemporalHistory(() => {
        useCanvasStore.setState((s) => ({
          nodes: s.nodes.map((n) => ({ ...n, selected: n.id === createdId })),
        }));
      });
      pulseFlashingNodes([createdId]);
      pulseHighlightNode(createdId);
      requestViewportFocus({ nodeIds: [createdId], highlight: true, ts: Date.now() });
    }

    showToast(toastText, 'success');
  };

  const processParams = {
    mode: 'process' as const,
    ...clipRange(startSec, endSec, audioDuration),
    fade_in_sec: fadeInSec,
    fade_out_sec: fadeOutSec,
    volume_gain_db: volumeGainDb,
    normalize_loudness: normalizeLoudness,
    speed: Number(speed.toFixed(2)),
    pitch_semitones: pitchSemitones,
    output_format: outputFormat,
  };

  const handleExportProcessedAudio = async () => {
    if (!guardWritable() || busy || enrollingClone) return;
    setBusy(true);
    const op = beginOperation(activeNode.id);
    try {
      const res = await clipAudioNodeApi(activeNode.id, { ...processParams, output_purpose: outputPurpose || undefined, save_to_canvas: true }, op.signal);
      await finalizeAudioClipSuccess(op, res, '零模型消耗 · 已导出精修音频节点');
    } catch (err) {
      if (!op.current()) return;
      const msg = err instanceof Error ? err.message : '导出精修音频失败';
      showToast(msg, 'warning');
      setComposerBanner({ kind: 'error', text: msg });
    } finally {
      if (op.ownsPanel()) setBusy(false);
    }
  };

  const handleEnrollVoiceClone = async (confirmOverwrite = false) => {
    if (!guardWritable() || busy || enrollingClone) return;
    const trimmedName = cloneName.trim();
    if (!trimmedName) {
      setCloneError('请先填写复刻音色名称');
      return;
    }
    const safeStart = Math.max(0, Math.min(startSec, Math.max(0, audioDuration - 0.2)));
    const safeEnd = Math.max(safeStart + 0.2, Math.min(endSec, audioDuration));
    if (Math.round(safeEnd * 1000) - Math.round(safeStart * 1000) < 3000) {
      setCloneError('选段时长不足 3 秒，请拉宽入出点至 3~20 秒清晰人声后再复刻');
      return;
    }
    const isIcl = isVolcengineIcl20Model(cloneModel);
    const trimmedSpeaker = cloneSpeakerId.trim();
    if (isIcl && trimmedSpeaker && !/^S_[A-Za-z0-9_-]{2,}$/.test(trimmedSpeaker)) {
      setCloneError('火山 ICL 2.0 槽位 ID 须以 S_ 开头（例如 S_xxxxxxxx）');
      return;
    }

    setEnrollingClone(true);
    setCloneError('');
    if (confirmOverwrite) {
      setCloneOverwriteInfo(null);
    }
    const op = beginOperation(activeNode.id);
    try {
      const rec = await enrollVoiceCloneApi({
        audio_node_id: activeNode.id,
        name: trimmedName,
        target_model: cloneModel,
        start_sec: Number(safeStart.toFixed(3)),
        end_sec: Number(safeEnd.toFixed(3)),
        ...(isIcl && trimmedSpeaker ? { speaker_id: trimmedSpeaker } : {}),
        confirm_overwrite: confirmOverwrite,
      }, op.signal);
      if (!op.current()) return;
      setCloneOverwriteInfo(null);
      setLastEnrolledClone(rec);
      const cacheNote = rec.cache_hit ? '（命中缓存 · 免重复扣费）' : '';
      const okMsg = `已复刻音色「${rec.name || trimmedName}」${cacheNote}，可在音频节点或角色卡中选用`;
      showToast(okMsg, 'success');
    } catch (err) {
      if (!op.current()) return;
      if (err instanceof VoiceCloneOverwriteConfirmError) {
        setCloneOverwriteInfo(err.info);
        setCloneError('');
        return;
      }
      setCloneOverwriteInfo(null);
      const msg = err instanceof Error ? err.message : '选段复刻音色失败';
      setCloneError(msg);
      showToast(msg, 'warning');
    } finally {
      if (op.ownsPanel()) setEnrollingClone(false);
    }
  };

  const handleExtractSubtitles = async () => {
    if (!guardWritable() || busy || enrollingClone) return;
    setBusy(true);
    setSubtitleError('');
    const op = beginOperation(activeNode.id);
    try {
      const hint = textHint.trim();
      const res = await clipAudioNodeApi(activeNode.id, {
        mode: 'extract_subtitles',
        dialogue_hint: hint && hint !== initialTranscript.current ? hint : null,
        save_to_canvas: true,
      }, op.signal);
      if (!res.node_id || !res.subtitle_text?.trim()) throw new Error('未收到有效的字幕节点，请检查台词后重试。');
      await finalizeAudioClipSuccess(op, res, '已生成 SRT 字幕节点，请预览并核对时间轴');
    } catch (err) {
      if (!op.current()) return;
      const msg = err instanceof Error ? err.message : '提取 SRT 字幕节点失败';
      setSubtitleError(msg);
    } finally {
      if (op.ownsPanel()) setBusy(false);
    }
  };

  const syncAudioDurationElement = (el: HTMLAudioElement) => {
    const rawDur = el.duration;
    waveform.observeDuration(rawDur);
    if (Number.isFinite(rawDur) && rawDur > 0) {
      const accurateDur = rawDur;
      setAudioDuration(accurateDur);
      setPlayheadSec((prev) => Math.max(0, Math.min(prev, accurateDur)));
      if (metadataLoadedNodeRef.current !== activeNode.id) {
        metadataLoadedNodeRef.current = activeNode.id;
        setStartSec(0);
        setEndSec(accurateDur);
      } else {
        setStartSec((prev) =>
          Math.max(0, Math.min(prev, Math.max(0, accurateDur - 0.2))),
        );
        setEndSec((prev) => updateTail(prev, audioDuration, accurateDur));
      }
    }
  };

  const selectedSegmentDur = Math.max(0, Math.round(endSec * 1000) - Math.round(startSec * 1000)) / 1000;
  const playheadRatio = audioDuration > 0 ? Math.min(1, Math.max(0, playheadSec / audioDuration)) : 0;

  return createPortal(
    <div
      {...modal}
      role="dialog"
      aria-modal="true"
      aria-label="音频剪辑与字幕提取工坊"
      style={{ zIndex: LAYERS.STUDIO }}
      onPointerDown={(e) => {
        backdropPointerDownRef.current = e.target === e.currentTarget;
      }}
      onPointerUp={(e) => {
        if (e.target !== e.currentTarget) {
          backdropPointerDownRef.current = false;
        }
      }}
      onClick={(e) => {
        const shouldClose =
          e.target === e.currentTarget &&
          backdropPointerDownRef.current &&
          !busy &&
          !enrollingClone;
        backdropPointerDownRef.current = false;
        if (shouldClose) openAudioStudio(null);
      }}
      className={`fixed inset-0 flex items-center justify-center p-4 sm:p-6 transition-opacity duration-180 ease-[cubic-bezier(0.2,0.8,0.2,1)] ${
        presence.active
          ? 'bg-scrim opacity-100'
          : 'pointer-events-none opacity-0'
      }`}
    >
      {source.pending && <StudioSourceNotice onContinue={source.accept} onClose={() => openAudioStudio(null)} />}
      <div
        inert={source.pending}
        onClick={(e) => e.stopPropagation()}
        className={`flex max-h-[calc(100dvh-32px)] sm:max-h-[calc(100dvh-48px)] w-full max-w-[940px] flex-col overflow-hidden rounded-[24px] border border-line bg-panel text-fg shadow-lm-lg transition-[opacity,transform] duration-200 ease-[cubic-bezier(0.2,0.8,0.2,1)] ${
          presence.active ? 'scale-100 opacity-100' : 'scale-[0.98] opacity-0'
        }`}
      >
        {/* Top Header Bar */}
        <header data-studio-toolbar className="grid min-h-[60px] shrink-0 grid-cols-[minmax(0,1fr)_auto] items-center justify-between gap-x-3 gap-y-1.5 border-b border-line px-5 py-2.5 sm:flex sm:px-6">
          {/* Left: Modality Icon + Source Node Title + Duration Spec */}
          <div className="flex min-w-0 items-center gap-2">
            <Music className="h-3.5 w-3.5 shrink-0 text-fg-muted" strokeWidth={1.75} />
            <span className="max-w-[180px] truncate text-body font-semibold text-fg">
              {activeNode.data.title || '音频节点'}
            </span>
            <Badge className="tabular-nums">{clipSeconds(audioDuration)}s</Badge>
          </div>

          {/* Center: SegmentedControl switching studio tools */}
          <div className="col-span-2 row-start-2 min-w-0 overflow-x-auto">
            <SegmentedControl
              ariaLabel="音频工具"
              panelId={panelId}
              size="sm"
              options={AUDIO_TOOL_OPTIONS}
              value={activeTool}
              onChange={(nextTool) => {
                if (!busy && !enrollingClone) openAudioStudio(activeNode.id, nextTool);
              }}
            />
          </div>

          {/* Right: Close IconButton */}
          <IconButton
            disabled={busy || enrollingClone}
            onClick={() => {
              if (!busy && !enrollingClone) openAudioStudio(null);
            }}
            aria-label="关闭音频工坊"
            className="lm-dismiss col-start-2 row-start-1 -mr-1.5"
          >
            <X className="h-4 w-4" />
          </IconButton>
        </header>

        {/* Body */}
        <div
          id={panelId}
          role="tabpanel"
          aria-labelledby={panelId + '-' + activeTool}
          className="lm-studio-layout grid min-h-0 flex-1 grid-cols-1 overflow-y-auto auto-rows-max md:auto-rows-[minmax(0,1fr)] md:grid-cols-[minmax(0,1fr)_348px] md:overflow-hidden">
          {/* Left Stage: Dark Studio Waveform & Audio Player */}
          <div className="flex min-w-0 flex-col items-center justify-between rounded-[12px] border border-line bg-[#0b0c0f] p-4 text-white sm:p-6 md:min-h-0 md:overflow-y-auto [&>*]:shrink-0 [color-scheme:dark]">
            <div className="flex w-full items-center justify-between gap-3">
              <div className="flex min-w-0 items-center gap-3">
                <span className="flex h-9 w-9 shrink-0 items-center justify-center rounded-[8px] border border-white/12 bg-white/[0.06] text-[var(--lm-mod-audio)]">
                  <AudioLines className="h-4 w-4" />
                </span>
                <div className="min-w-0">
                  <div className="truncate text-[13px] font-semibold text-white">
                    {activeNode.data.title || '音频片段'}
                  </div>
                  <div className="mt-0.5 truncate text-caption text-white/80 tabular-nums">
                    总时长 {clipSeconds(audioDuration)}s · 已选 {clipSeconds(selectedSegmentDur)}s
                  </div>
                </div>
              </div>

              <span className="rounded-[6px] border border-white/12 bg-white/[0.06] px-2 py-0.5 font-mono text-caption text-white/80 tabular-nums">
                {clipSeconds(playheadSec)}s
              </span>
            </div>

            {/* Interactive Scrubbable Waveform Bars (--lm-mod-audio in trim range vs subtle white outside) */}
            <div
              role="slider"
              tabIndex={0}
              aria-label={waveform.peaks ? '拖拽或点击波形定位音频播放位置' : '音频进度条'}
              aria-valuemin={0}
              aria-valuemax={audioDuration}
              aria-valuenow={playheadSec}
              title="拖拽或点击跳转试听（支持 ← / → 键微调）"
              onPointerDown={(e) => {
                if (e.button !== 0 && e.pointerType === 'mouse') return;
                e.stopPropagation();
                isScrubbingRef.current = true;
                try {
                  e.currentTarget.setPointerCapture(e.pointerId);
                } catch {
                  // ignore pointer capture error
                }
                e.currentTarget.focus({ preventScroll: true });
                handleWaveformClickSeek(e.clientX, e.currentTarget);
              }}
              onPointerMove={(e) => {
                if (!isScrubbingRef.current) return;
                handleWaveformClickSeek(e.clientX, e.currentTarget);
              }}
              onPointerUp={(e) => {
                if (!isScrubbingRef.current) return;
                isScrubbingRef.current = false;
                try {
                  e.currentTarget.releasePointerCapture(e.pointerId);
                } catch {
                  // ignore
                }
              }}
              onPointerCancel={() => {
                isScrubbingRef.current = false;
              }}
              onKeyDown={(e) => {
                const el = audioRef.current;
                if (!el || audioDuration <= 0) return;
                if (e.key === 'ArrowRight' || e.key === 'ArrowLeft') {
                  e.preventDefault();
                  e.stopPropagation();
                  const delta = e.key === 'ArrowRight' ? 1 : -1;
                  const next = Math.max(0, Math.min(audioDuration, (el.currentTime || 0) + delta));
                  setPlayheadSec(next);
                  try {
                    el.currentTime = next;
                  } catch {
                    // ignore
                  }
                } else if (e.key === 'Home' || e.key === 'End') {
                  e.preventDefault();
                  e.stopPropagation();
                  const next = e.key === 'Home' ? startSec : endSec;
                  setPlayheadSec(next);
                  try {
                    el.currentTime = next;
                  } catch {
                    // ignore
                  }
                }
              }}
              className="relative my-4 flex h-[clamp(56px,12dvh,112px)] w-full touch-none items-center justify-between gap-px rounded-[8px] py-2 outline-none focus-visible:ring-2 focus-visible:ring-accent/60 cursor-pointer select-none"
            >
              {!waveform.peaks && (
                <div aria-hidden className="relative h-2 w-full overflow-hidden rounded-full bg-white/15">
                  <span className="absolute inset-y-0 bg-[var(--lm-mod-audio)]"
                    style={{ left: (startSec / audioDuration) * 100 + '%', width: (endSec - startSec) / audioDuration * 100 + '%' }} />
                </div>
              )}
              <span aria-hidden className="pointer-events-none absolute inset-y-1 z-10 w-px bg-white"
                style={{ left: playheadRatio * 100 + '%' }} />
              {waveform.peaks?.map((hPct, idx, arr) => {
                const barRatio = (idx + 0.5) / arr.length;
                const inRatio = audioDuration > 0 ? startSec / audioDuration : 0;
                const outRatio = audioDuration > 0 ? endSec / audioDuration : 1;
                const inRange = barRatio >= inRatio && barRatio <= outRatio;
                const passedPlayhead = barRatio <= playheadRatio;
                return (
                  <span
                    key={idx}
                    style={{
                      height: `${hPct}%`,
                      backgroundColor: inRange
                        ? 'var(--lm-mod-audio)'
                        : 'rgba(255, 255, 255, 0.18)',
                    }}
                    className={`flex-1 rounded-[3px] transition-opacity duration-120 ${
                      inRange ? (passedPlayhead ? 'opacity-100' : 'opacity-78') : 'opacity-100'
                    }`}
                  />
                );
              })}
            </div>

            <div className="w-full space-y-2.5">
              <audio
                key={`source:${activeNode.id}:${studioSourceKey(activeNode.data.output)}`}
                ref={audioRef}
                src={activeAudioUrl}
                controls
                onPlay={() => useAudioPlaybackStore.getState().stop()}
                onLoadedMetadata={(e) => syncAudioDurationElement(e.currentTarget)}
                onDurationChange={(e) => syncAudioDurationElement(e.currentTarget)}
                onSeeked={(e) => {
                  if (!isScrubbingRef.current) {
                    setPlayheadSec(Math.min(audioDuration, Math.max(0, e.currentTarget.currentTime || 0)));
                  }
                }}
                onTimeUpdate={(e) => {
                  const cur = e.currentTarget.currentTime || 0;
                  if (!isScrubbingRef.current) {
                    setPlayheadSec(Math.min(audioDuration, Math.max(0, cur)));
                  }
                  const stopAt = previewStopAtRef.current;
                  if (stopAt !== null && cur >= stopAt) {
                    e.currentTarget.pause();
                    setPlayheadSec(startSec);
                    try {
                      e.currentTarget.currentTime = startSec;
                    } catch {
                      // ignore seek error
                    }
                    previewStopAtRef.current = null;
                    setPreviewingSegment(false);
                  }
                }}
                onEnded={() => {
                  previewStopAtRef.current = null;
                  setPreviewingSegment(false);
                }}
                onPause={() => {
                  if (previewStopAtRef.current !== null && audioRef.current?.paused) {
                    previewStopAtRef.current = null;
                    setPreviewingSegment(false);
                  }
                }}
                className="w-full"
              />

              <div className="flex flex-wrap items-center justify-between gap-1 text-[12px] text-white/75">
                <span className="text-white/65 tabular-nums">
                  选段：{clipSeconds(startSec)}s – {clipSeconds(endSec)}s
                </span>
                <button
                  type="button"
                  disabled={busy}
                  onClick={handlePreviewSegment}
                  className="inline-flex h-7 items-center gap-1.5 rounded-[8px] border border-white/15 bg-white/[0.08] px-2.5 text-[12px] font-medium text-white/90 transition-colors hover:bg-white/[0.14] hover:text-white disabled:pointer-events-none disabled:border-white/12 disabled:bg-white/[0.06] disabled:text-white/65 cursor-pointer"
                >
                  {previewingSegment ? (
                    <>
                      <Pause className="h-3 w-3 fill-current" />
                      <span>停止试听</span>
                    </>
                  ) : (
                    <>
                      <Play className="h-3 w-3 fill-current" />
                      <span>试听选段</span>
                    </>
                  )}
                </button>
              </div>
              {activeTool === 'trim' && <ProcessedAudition key={`processed:${activeNode.id}:${source.key}`} nodeId={activeNode.id}
                payload={processParams} start={startSec} end={endSec} duration={audioDuration}
                onStart={setStartSec} onEnd={setEndSec} sourceRef={audioRef} busy={busy || enrollingClone} />}
            </div>
          </div>

          {/* Right Inspector Panel */}
          <div className="flex min-w-0 flex-col justify-between rounded-[12px] border border-line bg-panel px-5 pt-5 pb-0 md:min-h-0 md:overflow-y-auto">
            {activeTool === 'trim' ? (
              <div className="space-y-3.5">
                <div className="flex items-center justify-between gap-2">
                  <span className="text-[14px] font-semibold text-fg">
                    音频裁剪与精修
                  </span>
                  <Badge tone="ok">零模型消耗</Badge>
                </div>

                {/* In / Out Sliders (Unified 0..audioDuration scale) */}
                <div className="space-y-2.5 rounded-[12px] border border-line bg-elevated p-3">
                  <div className="space-y-1">
                    <div className="flex justify-between text-caption text-fg-muted">
                      <span>入点</span>
                      <span className="font-mono font-medium text-fg tabular-nums">
                        {clipSeconds(startSec)}s
                      </span>
                    </div>
                    <Slider
                      min={0}
                      max={audioDuration}
                      step={0.001}
                      disabled={busy || enrollingClone}
                      value={Math.min(startSec, Math.max(0, endSec - 0.2))}
                      onChange={(v) => {
                        setStartSec(
                          Math.max(0, Math.min(v, endSec - 0.2)),
                        );
                        setCloneOverwriteInfo(null);
                      }}
                      ariaLabel="入点"
                    />
                  </div>

                  <div className="space-y-1">
                    <div className="flex justify-between text-caption text-fg-muted">
                      <span>出点</span>
                      <span className="font-mono font-medium text-fg tabular-nums">
                        {clipSeconds(endSec)}s
                      </span>
                    </div>
                    <Slider
                      min={0}
                      max={audioDuration}
                      step={0.001}
                      disabled={busy || enrollingClone}
                      value={Math.max(startSec + 0.2, Math.min(endSec, audioDuration))}
                      onChange={(v) => {
                        setEndSec(
                          Math.min(audioDuration, Math.max(startSec + 0.2, v)),
                        );
                        setCloneOverwriteInfo(null);
                      }}
                      ariaLabel="出点"
                    />
                  </div>
                </div>

                {/* Fade In / Fade Out & Gain & Loudness Normalization */}
                <div className="space-y-2.5 rounded-[12px] border border-line bg-elevated p-3">
                  <div className="grid grid-cols-2 gap-3">
                    <div className="space-y-1">
                      <div className="flex justify-between text-caption text-fg-muted">
                        <span>首部淡入</span>
                        <span className="font-mono text-fg tabular-nums">
                          {fadeInSec.toFixed(1)}s
                        </span>
                      </div>
                      <Slider
                        min={0}
                        max={5}
                        step={0.5}
                        disabled={busy}
                        value={fadeInSec}
                        onChange={setFadeInSec}
                        ariaLabel="首部淡入时长"
                      />
                    </div>

                    <div className="space-y-1">
                      <div className="flex justify-between text-caption text-fg-muted">
                        <span>尾部淡出</span>
                        <span className="font-mono text-fg tabular-nums">
                          {fadeOutSec.toFixed(1)}s
                        </span>
                      </div>
                      <Slider
                        min={0}
                        max={5}
                        step={0.5}
                        disabled={busy}
                        value={fadeOutSec}
                        onChange={setFadeOutSec}
                        ariaLabel="尾部淡出时长"
                      />
                    </div>
                  </div>

                  <div className="space-y-1">
                    <div className="flex items-center justify-between text-caption text-fg-muted">
                      <span className="inline-flex items-center gap-1">
                        <Volume2 className="h-3 w-3" />
                        <span>音量增益</span>
                      </span>
                      <span className="font-mono text-fg tabular-nums">
                        {volumeGainDb > 0 ? `+${volumeGainDb}` : volumeGainDb} dB
                      </span>
                    </div>
                    <Slider
                      min={-12}
                      max={12}
                      step={0.5}
                      disabled={busy}
                      value={volumeGainDb}
                      onChange={setVolumeGainDb}
                      ariaLabel="音量增益"
                    />
                  </div>

                  {/* Lossless Speed & Pitch Shift Sliders */}
                  <div className="space-y-2 border-t border-line pt-2.5">
                    <div className="space-y-1">
                      <div className="flex items-center justify-between text-caption text-fg-muted">
                        <span className="inline-flex items-center gap-1">
                          <Gauge className="h-3 w-3" />
                          <span>音频变速</span>
                        </span>
                        <div className="flex items-center gap-1.5">
                          {speed !== 1.0 && (
                            <button
                              type="button"
                              disabled={busy}
                              onClick={() => setSpeed(1.0)}
                              className="text-[10px] font-medium text-accent hover:underline cursor-pointer"
                            >
                              重置
                            </button>
                          )}
                          <span className="font-mono text-fg tabular-nums">
                            {speed.toFixed(2).replace(/0$/, '')}x
                          </span>
                        </div>
                      </div>
                      <Slider
                        min={0.5}
                        max={2.0}
                        step={0.05}
                        disabled={busy}
                        value={speed}
                        onChange={(v) => setSpeed(Number(v.toFixed(2)))}
                        ariaLabel="音频变速倍率"
                      />
                    </div>

                    <div className="space-y-1">
                      <div className="flex items-center justify-between text-caption text-fg-muted">
                        <span>音调微调（半音）</span>
                        <div className="flex items-center gap-1.5">
                          {pitchSemitones !== 0 && (
                            <button
                              type="button"
                              disabled={busy}
                              onClick={() => setPitchSemitones(0)}
                              className="text-[10px] font-medium text-accent hover:underline cursor-pointer"
                            >
                              重置
                            </button>
                          )}
                          <span className="font-mono text-fg tabular-nums">
                            {pitchSemitones > 0 ? `+${pitchSemitones}` : pitchSemitones} st
                          </span>
                        </div>
                      </div>
                      <Slider
                        min={-12}
                        max={12}
                        step={1}
                        disabled={busy}
                        value={pitchSemitones}
                        onChange={setPitchSemitones}
                        ariaLabel="音调半音偏移"
                      />
                    </div>
                  </div>

                  <div className="flex items-center justify-between gap-2 border-t border-line pt-2.5">
                    <span className="text-[12px] font-medium text-fg">
                      智能响度均衡 (EBU R128)
                    </span>
                    <Switch
                      size="sm"
                      disabled={busy}
                      checked={normalizeLoudness}
                      onChange={setNormalizeLoudness}
                      ariaLabel="智能响度均衡"
                    />
                  </div>
                </div>

                <label className="flex items-center justify-between gap-2 text-xs text-fg-muted">
                  精修副本用途
                  <select className="rounded-md border border-line bg-control p-1.5 text-fg" aria-label="精修副本用途"
                    value={outputPurpose} disabled={busy || enrollingClone}
                    onChange={e => setOutputPurpose(e.target.value as SoundRole | '')}>
                    <option value="">沿用原素材 · {soundNames[mediaSoundRole(activeNode.data)]}</option>
                    <option value="voice">配音 · A1</option>
                    <option value="sfx">音效 · A2</option>
                    <option value="music">配乐 · A3</option>
                    <option value="unknown">用途未选</option>
                  </select>
                </label>
                {/* Output Format SegmentedControl */}
                <div className="flex items-center justify-between gap-2">
                  <span className="text-[12px] font-medium text-fg-muted">导出封装格式</span>
                  <SegmentedControl
                    kind="radio" ariaLabel="输出格式"
                    size="sm"
                    value={outputFormat}
                    onChange={(fmt) => {
                      if (!busy) setOutputFormat(fmt);
                    }}
                    options={[
                      { value: 'wav', label: 'WAV' },
                      { value: 'mp3', label: 'MP3' },
                    ]}
                  />
                </div>

                {/* Enroll Selected Segment as My Cloned Voice */}
                <div className="rounded-[12px] border border-line bg-elevated p-3">
                  <button
                    type="button"
                    disabled={busy || enrollingClone}
                    onClick={() => {
                      setClonePanelOpen((v) => !v);
                      setCloneError('');
                      setCloneOverwriteInfo(null);
                    }}
                    className="flex w-full items-center justify-between gap-2 text-left cursor-pointer disabled:opacity-50"
                  >
                    <div className="flex min-w-0 items-center gap-1.5">
                      <Sparkles className="h-3.5 w-3.5 shrink-0 text-accent" />
                      <span className="text-[12px] font-semibold text-fg">
                        选段复刻为我的音色
                      </span>
                      <span className="rounded-[5px] border border-line bg-panel px-1.5 py-0.5 font-mono text-[10px] text-fg-faint tabular-nums">
                        {clipSeconds(selectedSegmentDur)}s
                      </span>
                    </div>
                    {clonePanelOpen ? (
                      <ChevronUp className="h-3.5 w-3.5 shrink-0 text-fg-faint" />
                    ) : (
                      <ChevronDown className="h-3.5 w-3.5 shrink-0 text-fg-faint" />
                    )}
                  </button>

                  {clonePanelOpen && (
                    <div className="mt-2.5 space-y-2.5 border-t border-line pt-2.5">
                      <div className="flex items-center justify-between text-[11px]">
                        <span className="text-fg-muted tabular-nums">
                          区间：{clipSeconds(startSec)}s – {clipSeconds(endSec)}s
                        </span>
                        {selectedSegmentDur < 3 ? (
                          <span className="font-medium text-warn">需 ≥3s 清晰人声</span>
                        ) : selectedSegmentDur > 20 ? (
                          <span className="font-medium text-warn">&gt;20s 自动裁最佳段</span>
                        ) : (
                          <span className="font-medium text-ok">3~20s 最佳复刻时长</span>
                        )}
                      </div>

                      <div className="space-y-1">
                        <label className="block text-[11px] font-medium text-fg-muted">
                          音色名称
                        </label>
                        <Input
                          type="text"
                          disabled={enrollingClone || busy || !canEditActiveCanvas}
                          maxLength={48}
                          value={cloneName}
                          onChange={(e) => {
                            setCloneName(e.target.value);
                            if (cloneError) setCloneError('');
                          }}
                          placeholder="例如：林夏原声 / 宝宝萌音"
                        />
                      </div>

                      <div className="space-y-1">
                        <label className="block text-[11px] font-medium text-fg-muted">
                          复刻引擎
                        </label>
                        <select
                          disabled={enrollingClone || busy || !canEditActiveCanvas}
                          value={cloneModel}
                          onChange={(e) => {
                            setCloneModel(e.target.value);
                            setCloneOverwriteInfo(null);
                            setCloneError('');
                          }}
                          className="h-8 w-full rounded-[8px] border border-line bg-control px-2.5 text-[12px] text-fg outline-none focus:border-accent"
                        >
                          {VOICE_CLONE_MODELS.map((m) => (
                            <option key={m.id} value={m.id}>
                              {m.label}
                              {m.recommended ? '（推荐 · 仅需百炼 Key）' : ''}
                            </option>
                          ))}
                        </select>
                      </div>

                      {isVolcengineIcl20Model(cloneModel) && (
                        <div className="space-y-2 rounded-[8px] border border-warn/35 bg-warn/10 p-2.5">
                          <div className="flex items-start gap-1.5 text-[11px] leading-snug text-amber-800 dark:text-warn">
                            <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
                            <span>
                              火山 ICL 2.0 每个 S_... 槽位仅限 10 次覆写训练。新槽位或相同参考音缓存可直接复刻；若覆写已有音色将先提示槽位名与剩余额度确认。
                            </span>
                          </div>
                          <Input
                            type="text"
                            disabled={enrollingClone || busy || !canEditActiveCanvas}
                            value={cloneSpeakerId}
                            onChange={(e) => {
                              setCloneSpeakerId(e.target.value);
                              setCloneOverwriteInfo(null);
                              if (cloneError) setCloneError('');
                            }}
                            placeholder="可选 S_... 槽位 ID（留空使用设置默认槽位）"
                            className="font-mono text-[11px]"
                          />
                        </div>
                      )}

                      {cloneOverwriteInfo && (
                        <div className="space-y-2 rounded-[8px] border border-warn/50 bg-warn/12 p-2.5 text-[11px]">
                          <div className="flex items-start gap-1.5 text-amber-900 dark:text-warn">
                            <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
                            <div className="space-y-0.5 leading-snug">
                              <div className="font-semibold">
                                确认覆写火山 ICL 2.0 槽位
                                {cloneOverwriteInfo.speaker_id
                                  ? ` (${cloneOverwriteInfo.speaker_id})`
                                  : ''}
                              </div>
                              <div>
                                当前槽位已绑定「{cloneOverwriteInfo.existing_name || '未命名音色'}
                                」，已训练 {cloneOverwriteInfo.train_count}/
                                {cloneOverwriteInfo.max_train_count} 次（剩余{' '}
                                {cloneOverwriteInfo.remaining_train_count} 次）。
                                继续覆写将消耗 1 次训练额度。
                              </div>
                            </div>
                          </div>
                          <div className="flex items-center justify-end gap-2">
                            <Button
                              variant="secondary"
                              size="sm"
                              disabled={enrollingClone || busy}
                              onClick={() => setCloneOverwriteInfo(null)}
                            >
                              取消
                            </Button>
                            <Button
                              variant="primary"
                              size="sm"
                              loading={enrollingClone}
                              disabled={
                                enrollingClone ||
                                busy ||
                                cloneOverwriteInfo.remaining_train_count <= 0
                              }
                              onClick={() => void handleEnrollVoiceClone(true)}
                            >
                              确认覆写并消耗 1 次额度
                            </Button>
                          </div>
                        </div>
                      )}

                      {cloneError && (
                        <div className="rounded-[7px] border border-danger/30 bg-danger/10 px-2.5 py-1.5 text-[11px] text-danger">
                          {cloneError}
                        </div>
                      )}

                      {lastEnrolledClone && (
                        <div className="flex items-center gap-1.5 rounded-[7px] border border-ok/30 bg-ok/10 px-2.5 py-1.5 text-[11px] text-ok">
                          <Check className="h-3.5 w-3.5 shrink-0" />
                          <span className="truncate">
                            已就绪：{lastEnrolledClone.name}（{lastEnrolledClone.id}）
                          </span>
                        </div>
                      )}

                      <Button
                        variant="secondary"
                        size="sm"
                        loading={enrollingClone}
                        disabled={
                          busy ||
                          enrollingClone ||
                          !canEditActiveCanvas ||
                          selectedSegmentDur < 3 ||
                          !cloneName.trim()
                        }
                        onClick={() => void handleEnrollVoiceClone(false)}
                        icon={<Mic className="h-3.5 w-3.5" />}
                        className="w-full"
                      >
                        {enrollingClone ? '正在复刻音色...' : '复刻当前选段为我的音色'}
                      </Button>
                    </div>
                  )}
                </div>
              </div>
            ) : (
              <div className="space-y-3.5">
                <div className="text-[14px] font-semibold text-fg">
                  提取 SRT 字幕
                </div>

                <Textarea
                  rows={7}
                  aria-label="字幕台词或 SRT"
                  disabled={busy}
                  value={textHint}
                  onChange={(e) => {
                    setTextHint(e.target.value);
                    setSubtitleError('');
                  }}
                  placeholder="粘贴台词或 SRT 字幕，留空时使用音频原有内容或自动识别…"
                  className="resize-none"
                />
                <p className="text-xs leading-relaxed text-fg-muted">
                  优先复用已有时间轴。识别或对齐台词可能调用模型并产生费用，按实际用量计费。无法对齐时会按台词长度估算时间。
                </p>
                {typeof transcriptReference === 'string' && transcriptReference.trim() && (
                  <details className="text-xs leading-relaxed text-fg-muted">
                    <summary className="cursor-pointer">原始台词（仅供核对）</summary>
                    <p>原文可能包含已剪掉的片段，不会自动用于字幕识别。</p>
                    <p className="whitespace-pre-wrap break-words">{transcriptReference}</p>
                  </details>
                )}
                {subtitleError && (
                  <p role="alert" className="whitespace-pre-wrap break-words text-xs leading-relaxed text-danger">
                    {subtitleError}
                  </p>
                )}
              </div>
            )}

            {/* Sticky Primary CTA Footer */}
            <div className="md:sticky bottom-0 mt-4 space-y-2 border-t border-line bg-panel pt-3 pb-5">
              {activeTool === 'trim' ? (
                <Button
                  variant="primary"
                  loading={busy}
                  disabled={!canEditActiveCanvas || enrollingClone}
                  onClick={() => void handleExportProcessedAudio()}
                  icon={<Scissors className="h-3.5 w-3.5" />}
                  className="w-full"
                >
                  导出精修副本 · 不消耗模型额度
                </Button>
              ) : (
                <Button
                  variant="primary"
                  loading={busy}
                  disabled={!canEditActiveCanvas || enrollingClone}
                  onClick={() => void handleExtractSubtitles()}
                  icon={<Captions className="h-3.5 w-3.5" />}
                  className="w-full"
                >
                  {subtitleError ? '重试提取字幕' : '生成相连 SRT 字幕节点'}
                </Button>
              )}

              {!canEditActiveCanvas && (
                <div className="text-[11px] leading-relaxed text-fg-faint">
                  当前为只读浏览模式，申请编辑权限后可导出精修音频或生成字幕节点。
                </div>
              )}
            </div>
          </div>
        </div>
      </div>
    </div>,
    document.body,
  );
}
