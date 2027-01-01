import { useCopy } from '@/lib/localeText';
import { TimelineSource } from './TimelineSource';
import { useAuthStore } from '@/store/useAuthStore';
import { deliveryName, deliveryStatus, PrintPreview, projectDelivery } from './Delivery';
import { invalidCaption } from './subtitleImport';
import { audioOverruns, extendLastToFitAudio } from './timelineAudio';
import { requestTimelineCancel, timelineOrigin } from './useTimelineJobPolling';
import { useEffect, useId, useMemo, useState } from 'react';
import {
  AlertTriangle,
  Archive,
  Captions,
  CheckCircle2,
  Crosshair,
  Download,
  FileText,
  Film,
  Image as ImageIcon,
  Link2,
  Loader2,
  Mic,
  Music,
  Plus,
  Printer,
  RefreshCw,
  Scissors,
  SlidersHorizontal,
  Sparkles,
  Trash2,
  Volume2,
  VolumeX,
  X,
} from 'lucide-react';
import { downloadMediaFile } from '@/api/library';
import {
  exportTimelineBundleApi,
  exportTimelineSrtApi,
  isTerminalTimelineJobStatus,
  type TimelineClipAudioMode,
  type TimelineRenderJob,
  type TimelineResolution,
  type TimelineSaveMode,
} from '@/api/timeline';
import {
  Badge,
  Button,
  HelpTip,
  Input,
  SegmentedControl,
  Slider,
  Switch,
  Textarea,
} from '@/components/ui';
import { useCanvasStore } from '@/store/useCanvasStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import type { LumenMediaNode } from '@/types/canvas';
import { downloadTextFile } from './canvasMedia';
import {
  downloadStoryboardMarkdown,
  storyboardDocument,
  type StoryboardExportInput,
  type StoryboardShot,
} from './storyboardExport';
import {
  addCueAt,
  removeOfflineItems,
  removeSelected,
  setTransition,
  splitAtPlayhead,
  updateAudioClip,
  updateCue,
  updateVideoClip,
} from './timelineActions';
import {
  audioClipDuration,
  autoAnchorAt,
  clamp,
  collectAllIds,
  formatSec,
  formatTimecode,
  formatVideoMeasurement,
  normalizeSpecClient,
  parseSrtToCues,
  round2,
  round3,
  serializeCuesToSrt,
  splitProblem,
  validateSpecForRender,
} from './timelineMath';
import { useTimelineStudio } from './TimelineStudioContext';
import {
  CANVAS_RATIO_OPTIONS,
  IMAGE_MOTION_OPTIONS,
  SUBTITLE_PRESET_OPTIONS,
  TIMELINE_LIMITS,
  type TimelineImageMotion,
  type TimelineSubtitlePreset,
  type TimelineTransitionType,
  TRANSITION_OPTIONS,
} from './types';

export type InspectorTab = 'clip' | 'export';

export interface ClipInspectorPanelProps {
  tab: InspectorTab;
  onTabChange: (tab: InspectorTab) => void;
  saveMode: TimelineSaveMode;
  onSaveModeChange: (mode: TimelineSaveMode) => void;
  renderJob: TimelineRenderJob | undefined;
  retrySync?: () => void;
  renderStarting: boolean;
  onStartRender: () => void;
  onCancelRender: () => void;
  onLocateNodeOnCanvas?: (nodeId: string) => void;
  canvasTitle: string;
}

/* ------------------------------------------------------------------ */
/* Pro NLE NumericField (never fights mid-typing decimals or '-')      */
/* ------------------------------------------------------------------ */

interface NumericFieldProps {
  value: number;
  min?: number;
  max?: number;
  step?: number;
  decimals?: number;
  unit?: string;
  disabled?: boolean;
  title?: string;
  ariaLabel: string;
  onCommit: (next: number) => void;
}

function formatNum(v: number, decimals: number): string {
  const factor = Math.pow(10, decimals);
  const r = Math.round(v * factor) / factor;
  return String(r);
}

function NumericField({
  value,
  min = -Infinity,
  max = Infinity,
  step = 0.1,
  decimals = 2,
  unit,
  disabled = false,
  title,
  ariaLabel,
  onCommit,
}: NumericFieldProps) {
  const [draft, setDraft] = useState(() => formatNum(value, decimals));
  const [focused, setFocused] = useState(false);

  useEffect(() => {
    if (!focused) {
      setDraft(formatNum(value, decimals));
    }
  }, [value, decimals, focused]);

  const commitRaw = (raw: string) => {
    const parsed = Number(raw.trim());
    if (!Number.isFinite(parsed)) {
      setDraft(formatNum(value, decimals));
      return;
    }
    const clamped = clamp(parsed, min, max);
    const factor = Math.pow(10, decimals);
    const rounded = Math.round(clamped * factor) / factor;
    setDraft(String(rounded));
    if (Math.abs(rounded - value) > 1e-6) {
      onCommit(rounded);
    }
  };

  return (
    <div className="relative flex items-center">
      <input
        type="text"
        inputMode="decimal"
        value={draft}
        disabled={disabled}
        title={title}
        aria-label={ariaLabel}
        onFocus={() => setFocused(true)}
        onChange={(e) => setDraft(e.target.value)}
        onBlur={(e) => {
          setFocused(false);
          commitRaw(e.target.value);
        }}
        onKeyDown={(e) => {
          if (e.key === 'Enter') {
            e.preventDefault();
            commitRaw(draft);
            (e.currentTarget as HTMLInputElement).blur();
          } else if (e.key === 'Escape') {
            e.preventDefault();
            setDraft(formatNum(value, decimals));
            (e.currentTarget as HTMLInputElement).blur();
          } else if (e.key === 'ArrowUp' || e.key === 'ArrowDown') {
            e.preventDefault();
            const dir = e.key === 'ArrowUp' ? 1 : -1;
            const mult = e.shiftKey ? 10 : 1;
            const base = Number.isFinite(Number(draft)) ? Number(draft) : value;
            const next = clamp(base + dir * step * mult, min, max);
            const factor = Math.pow(10, decimals);
            const rounded = Math.round(next * factor) / factor;
            setDraft(String(rounded));
            onCommit(rounded);
          }
        }}
        className={`h-7 w-full rounded-[8px] border border-line bg-control/65 px-2 font-mono text-[12px] text-fg tabular-nums outline-none transition-colors focus:border-accent/65 focus:bg-panel disabled:opacity-45 ${
          unit ? 'pr-7' : ''
        }`}
      />
      {unit && (
        <span className="pointer-events-none absolute right-2 text-[11px] text-fg-faint">
          {unit}
        </span>
      )}
    </div>
  );
}

function FieldLabel({ label, hint }: { label: string; hint?: string }) {
  return (
    <div className="mb-1 flex items-center justify-between text-[11px] text-fg-muted">
      <span className="font-medium">{label}</span>
      {hint && <span className="font-mono text-[10px] text-fg-faint tabular-nums">{hint}</span>}
    </div>
  );
}

/* ------------------------------------------------------------------ */
/* ClipInspectorPanel                                                  */
/* ------------------------------------------------------------------ */

export function ClipInspectorPanel({
  tab,
  onTabChange,
  saveMode,
  onSaveModeChange,
  renderJob: activeRender,
  retrySync,
  renderStarting,
  onStartRender,
  onCancelRender,
  onLocateNodeOnCanvas,
  canvasTitle,
}: ClipInspectorPanelProps) {
  const studio = useTimelineStudio();
  const {
    state,
    playback,
    resolveMedia,
    mediaStatus,
    timelineTitle,
    setTimelineTitle,
    canEdit,
    isAuthenticated,
    canvasId,
    runAction,
    notify,
  } = studio;
  const { spec, layout, selection } = state;

  const copy = useCopy();
  const panelId = useId();
  const [srtImportOpen, setSrtImportOpen] = useState(false);
  const [srtDraft, setSrtDraft] = useState('');
  const [exportingSrt, setExportingSrt] = useState(false);
  const [sheet, setSheet] = useState<{ html: string; input: StoryboardExportInput; documentKey: string } | null>(null);
  const [downloads, setDownloads] = useState<Record<string, string>>({});
  const [failures, setFailures] = useState<Record<string, string>>({});
  const revision = (state.baseRevision ? 'r' + state.baseRevision : '草稿') + (state.dirty ? '-编辑中' : '');
  // Consecutive unsaved edits can share a revision but have different content.
  const documentKey = JSON.stringify([state.getSessionEpoch(), state.nodeId, state.getEditKey(), revision]);
  const userId = useAuthStore(s => s.user?.id);
  const jobs = useRuntimeStore(s => s.timelineRenderJobs);
  const renderJob = useMemo(() => activeRender ?? projectDelivery(jobs, canvasId, state.nodeId, userId, 'render'),
    [activeRender, jobs, canvasId, state.nodeId, userId]);
  const [preparingPdf, setPreparingPdf] = useState(false);
  const [downloadingMp4, setDownloadingMp4] = useState(false);
  const [downloadingZip, setDownloadingZip] = useState(false);
  const [startedBundleId, setBundleJobId] = useState<string | null>(null);
  const canLocate = useCanvasStore(s => Boolean(renderJob?.result?.node_id &&
    s.nodes.some(node => node.id === renderJob.result?.node_id && !node.hidden)));
  const [bundleStarting, setBundleStarting] = useState(false);
  const bundleJob = useMemo(() => {
    const local = startedBundleId ? jobs[startedBundleId] : undefined;
    if (local && local.canvas_id === canvasId && local.user_id === userId &&
        local.client_timeline_node_id === state.nodeId) return local;
    return projectDelivery(jobs, canvasId, state.nodeId, userId, 'bundle');
  }, [startedBundleId, jobs, canvasId, state.nodeId, userId]);

  const { offlineList, updatedList } = useMemo(() => {
    const off: { key: string; label: string }[] = [];
    const upd: { key: string; label: string }[] = [];
    const check = (key: string, label: string) => {
      const st = mediaStatus[key];
      if (st === 'offline') off.push({ key, label });
      else if (st === 'updated') upd.push({ key, label });
    };
    spec.video_clips.forEach((c, i) => check(c.clip_id, c.title || `镜头 ${i + 1}`));
    spec.voice_clips.forEach((c, i) => check(c.clip_id, c.title || `配音 ${i + 1}`));
    spec.sfx_clips.forEach((c, i) => check(c.clip_id, c.title || `音效 ${i + 1}`));
    if (spec.bgm) check('bgm', spec.bgm.title || '背景配乐');
    return { offlineList: off, updatedList: upd };
  }, [mediaStatus, spec.bgm, spec.sfx_clips, spec.video_clips, spec.voice_clips]);

  /* -------------------------- Selected Item Lookup -------------------------- */

  const selectedVideoIdx =
    selection?.kind === 'video'
      ? spec.video_clips.findIndex((c) => c.clip_id === selection.id)
      : -1;
  const selectedVideo = selectedVideoIdx >= 0 ? spec.video_clips[selectedVideoIdx] : null;
  // The playback clock does not rerender the inspector on every frame.
  // Subscribe only to transitions between legal and illegal cut positions.
  const [splitWarning, setSplitWarning] = useState<string | null>('请先选择镜头');
  useEffect(() => {
    const lay = selectedVideo && layout.by_id[selectedVideo.clip_id];
    if (!selectedVideo || !lay) return;
    let last: string | null | undefined;
    return playback.subscribe(t => {
      const issue = splitProblem(selectedVideo, t - lay.start_sec);
      if (issue !== last) setSplitWarning(issue);
      last = issue;
    });
  }, [selectedVideo, layout, playback]);
  const selectedVoice =
    selection?.kind === 'voice'
      ? spec.voice_clips.find((c) => c.clip_id === selection.id) ?? null
      : null;
  const selectedSfx =
    selection?.kind === 'sfx'
      ? spec.sfx_clips.find((c) => c.clip_id === selection.id) ?? null
      : null;
  const selectedCue =
    selection?.kind === 'cue'
      ? spec.subtitle?.cues.find((c) => c.id === selection.id) ?? null
      : null;
  const selectedBgm = selection?.kind === 'bgm' ? spec.bgm : null;

  /* -------------------------- Export Handlers -------------------------- */

  const handleExportSrt = async () => {
    const cues = spec.subtitle?.cues ?? [];
    if (cues.length === 0) {
      notify('当前时间轴没有字幕条可导出', 'warning');
      return;
    }
    if (cues.some(c => invalidCaption(c.text))) {
      notify('字幕正文含残留时间码，请修正后再导出', 'warning');
      return;
    }
    if (!canvasId || !isAuthenticated) {
      const localSrt = serializeCuesToSrt(cues);
      downloadTextFile(`${deliveryName(timelineTitle || canvasTitle, revision)}.srt`, localSrt);
      setFailures(d => ({ ...d, srt: '' }));
      setDownloads((d) => ({ ...d, srt: documentKey }));
      notify('SRT 字幕下载已发起', 'success');
      return;
    }
    setExportingSrt(true);
    try {
      const res = await exportTimelineSrtApi(canvasId, spec, timelineTitle.trim() || undefined);
      downloadTextFile(`${deliveryName(timelineTitle || canvasTitle, revision)}.srt`, res.text);
      setFailures(d => ({ ...d, srt: '' }));
      setDownloads((d) => ({ ...d, srt: documentKey }));
      notify('SRT 字幕下载已发起', 'success');
    } catch (err) {
      setFailures(d => ({ ...d, srt: documentKey }));
      notify(err instanceof Error ? err.message : '导出字幕失败', 'warning');
    } finally {
      setExportingSrt(false);
    }
  };

  const bundleBusy =
    bundleStarting || Boolean(bundleJob && !isTerminalTimelineJobStatus(bundleJob.status));

  const handleExportBundle = async () => {
    if (!canvasId || !isAuthenticated || bundleBusy) return;
    if (spec.subtitle?.cues.some(c => invalidCaption(c.text))) {
      notify('字幕正文含残留时间码，请修正后再导出', 'warning');
      return;
    }
    const issues = validateSpecForRender(spec, layout);
    if (issues.length > 0) {
      notify(issues[0], 'warning');
      return;
    }
    const over = audioOverruns(spec, layout.total_duration_sec);
    if (over.length && !window.confirm(
      over.map(item => item.message).join('\n') + '\n按当前片长继续导出工程包吗？取消后可在导出面板延长末镜。',
    )) return;
    if (offlineList.length > 0) {
      notify('存在离线片段，将在 FCPXML 中以 <gap> 空隙占位导出', 'info');
    }
    const origin = timelineOrigin(canvasId, state.draftJobs);
    const session = state.getSessionEpoch();
    const current = () => origin.current() && state.getSessionEpoch() === session;
    setBundleStarting(true);
    try {
      const res = await exportTimelineBundleApi(
        canvasId,
        normalizeSpecClient(spec),
        timelineTitle.trim() || undefined,
      );
      const tracked = origin.track({
        job_id: res.job_id,
        canvas_id: canvasId,
        kind: 'bundle',
        quality: 'final',
        save_mode: 'export_only',
        status: 'queued',
        progress: 0,
        stage: '打包媒体与 FCPXML…',
        result: null,
        error: null,
        client_timeline_node_id: state.nodeId,
        client_revision_label: revision,
      });
      if (tracked && current()) setBundleJobId(res.job_id);
    } catch (err) {
      if (current()) notify(err instanceof Error ? err.message : '提交工程包导出失败', 'warning');
    } finally {
      if (current()) setBundleStarting(false);
    }
  };

  const buildStoryboardInput = (): StoryboardExportInput | null => {
    const nodesById = new Map(
      useCanvasStore
        .getState()
        .nodes.filter((n): n is LumenMediaNode => n.type === 'mediaNode')
        .map((n) => [n.id, n]),
    );
    const shots: StoryboardShot[] = [];
    spec.video_clips.forEach((clip, idx) => {
      const lay = layout.by_id[clip.clip_id];
      const node = nodesById.get(clip.node_id);
      if (!node || !lay) return;
      shots.push({
        node,
        title: clip.title || node.data.title || `镜头 ${idx + 1}`,
        startSec: lay.start_sec,
        durationSec: lay.effective_duration_sec,
      });
    });
    if (shots.length === 0) {
      notify('没有可导出的画布镜头节点', 'warning');
      return null;
    }
    const audioTitles: string[] = [];
    if (spec.bgm?.title) audioTitles.push(`配乐：${spec.bgm.title}`);
    spec.voice_clips.forEach((v) => {
      if (v.title) audioTitles.push(`配音：${v.title}`);
    });
    const subtitleText =
      spec.subtitle && spec.subtitle.cues.length > 0
        ? serializeCuesToSrt(spec.subtitle.cues)
        : '';
    return {
      canvasTitle: canvasTitle || '当前画布',
      sheetTitle: (timelineTitle.trim() || canvasTitle || '分镜脚本') + ' · ' + revision,
      shots,
      totalDurationSec: layout.total_duration_sec,
      audioTitles,
      subtitleText,
      subtitleTitle: spec.subtitle?.cues.length ? `共 ${spec.subtitle.cues.length} 条字幕` : undefined,
    };
  };

  const handleExportPdf = async () => {
    if (preparingPdf) return;
    const input = buildStoryboardInput();
    if (!input) return;
    setPreparingPdf(true);
    try {
      const html = await storyboardDocument(input);
      setSheet({ html, input, documentKey });
    } catch {
      notify('分镜预览失败，可直接下载 Markdown 分镜单。', 'warning');
    } finally {
      setPreparingPdf(false);
    }
  };

  const handleExportMarkdown = () => {
    const input = buildStoryboardInput();
    if (!input) return;
    downloadStoryboardMarkdown(input);
    setDownloads((d) => ({ ...d, md: documentKey }));
    notify('分镜单下载已发起', 'success');
  };

  const handleDownloadMp4 = async () => {
    const url = renderJob?.result?.url;
    if (!url || downloadingMp4) return;
    setDownloadingMp4(true);
    try {
      const targetCanvasId = renderJob?.canvas_id || canvasId || undefined;
      const targetNodeId =
        renderJob?.result?.node_id ||
        renderJob?.client_timeline_node_id ||
        state.nodeId ||
        undefined;
      await downloadMediaFile(
        url,
        `${deliveryName(timelineTitle || canvasTitle, revision, renderJob)}.mp4`,
        {
          ...(targetCanvasId ? { canvasId: targetCanvasId } : {}),
          ...(targetNodeId ? { nodeId: targetNodeId } : {}),
        },
      );
      setFailures(d => ({ ...d, mp4: '' }));
      setDownloads((d) => ({ ...d, mp4: renderJob.job_id }));
    } catch (err) {
      setFailures(d => ({ ...d, mp4: renderJob.job_id }));
      notify(err instanceof Error ? err.message : '下载成片 MP4 失败', 'warning');
    } finally {
      setDownloadingMp4(false);
    }
  };

  const handleDownloadZip = async () => {
    const url = bundleJob?.result?.url;
    if (!url || downloadingZip) return;
    setDownloadingZip(true);
    try {
      const targetCanvasId = bundleJob?.canvas_id || canvasId || undefined;
      const targetNodeId =
        bundleJob?.result?.node_id ||
        bundleJob?.client_timeline_node_id ||
        state.nodeId ||
        undefined;
      await downloadMediaFile(
        url,
        `${deliveryName(timelineTitle || canvasTitle, revision, bundleJob)}_fcpxml.zip`,
        {
          ...(targetCanvasId ? { canvasId: targetCanvasId } : {}),
          ...(targetNodeId ? { nodeId: targetNodeId } : {}),
        },
      );
      setFailures(d => ({ ...d, zip: '' }));
      setDownloads((d) => ({ ...d, zip: bundleJob.job_id }));
    } catch (err) {
      setFailures(d => ({ ...d, zip: bundleJob.job_id }));
      notify(err instanceof Error ? err.message : '下载工程包 ZIP 失败', 'warning');
    } finally {
      setDownloadingZip(false);
    }
  };

  /* -------------------------- Clip Tab Renderers -------------------------- */

  const renderStatusBanner = (statusKey: string) => {
    const st = mediaStatus[statusKey];
    if (st === 'offline') {
      return (
        <div className="flex items-center justify-between gap-2 rounded-[8px] border border-danger/35 bg-danger/12 px-2.5 py-1.5 text-[11px] text-danger">
          <span className="inline-flex items-center gap-1 font-medium">
            <AlertTriangle className="h-3.5 w-3.5 shrink-0" />
            源节点已删除或无可用媒体
          </span>
          {selection && (
            <button
              type="button"
              onClick={() => runAction((s) => removeSelected(s, selection))}
              className="shrink-0 font-semibold underline cursor-pointer"
            >
              移除此段
            </button>
          )}
        </div>
      );
    }
    if (st === 'unknown') {
      return <p className="text-[11px] text-warn">来源版本或片段标识待核，已保留工程记录。</p>;
    }
    if (st === 'updated') {
      return (
        <div className="flex items-center justify-between gap-2 rounded-[8px] border border-warn/35 bg-warn/12 px-2.5 py-1.5 text-[11px] text-warn">
          <span>素材版本与工程记录不同</span>
          <button
            type="button"
            onClick={() => studio.requestAlignment(statusKey)}
            className="inline-flex shrink-0 items-center gap-1 font-semibold underline cursor-pointer"
          >
            <RefreshCw className="h-3 w-3" />
            重新对齐
          </button>
        </div>
      );
    }
    return null;
  };

  const renderAnchorSection = (
    item: { start_sec: number; anchor_clip_id: string | null; anchor_offset_sec: number },
    onUpdateAnchor: (patch: {
      start_sec?: number;
      anchor_clip_id: string | null;
      anchor_offset_sec: number;
    }) => void,
  ) => {
    const isAnchored = Boolean(item.anchor_clip_id);
    return (
      <div className="space-y-2 rounded-[10px] border border-line bg-control/35 p-2.5">
        <div className="flex items-center justify-between gap-2">
          <div className="flex items-center gap-1.5 text-[12px] font-medium text-fg">
            <Link2 className="h-3.5 w-3.5 text-accent" />
            <span>磁性锚定到镜头</span>
          </div>
          <Switch
            size="sm"
            checked={isAnchored}
            ariaLabel="磁性锚定到镜头"
            onChange={(on) => {
              if (!on) {
                onUpdateAnchor({ anchor_clip_id: null, anchor_offset_sec: 0 });
              } else {
                const auto = autoAnchorAt(layout, item.start_sec);
                onUpdateAnchor(auto);
              }
            }}
          />
        </div>
        {isAnchored && (
          <div className="grid grid-cols-2 gap-2 pt-0.5">
            <div className="min-w-0">
              <FieldLabel label="目标镜头" />
              <select
                value={item.anchor_clip_id ?? ''}
                onChange={(e) => {
                  const targetId = e.target.value || null;
                  if (!targetId) {
                    onUpdateAnchor({ anchor_clip_id: null, anchor_offset_sec: 0 });
                    return;
                  }
                  const targetLay = layout.by_id[targetId];
                  const nextOffset = targetLay ? round3(item.start_sec - targetLay.start_sec) : 0;
                  onUpdateAnchor({ anchor_clip_id: targetId, anchor_offset_sec: nextOffset });
                }}
                aria-label="锚定目标镜头"
                title={(() => {
                  const idx = spec.video_clips.findIndex(
                    (vc) => vc.clip_id === item.anchor_clip_id,
                  );
                  if (idx < 0) return undefined;
                  const vc = spec.video_clips[idx];
                  return `#${String(idx + 1).padStart(2, '0')} · ${vc.title || `镜头 ${idx + 1}`}`;
                })()}
                className="block h-7 w-full max-w-full min-w-0 truncate rounded-[8px] border border-line bg-control/65 px-2 text-[12px] text-fg outline-none focus:border-accent/65"
              >
                {spec.video_clips.map((vc, idx) => {
                  const fullTitle = (vc.title || `镜头 ${idx + 1}`).trim();
                  const optionTitle =
                    fullTitle.length > 16 ? `${fullTitle.slice(0, 16)}…` : fullTitle;
                  return (
                    <option key={vc.clip_id} value={vc.clip_id} title={fullTitle}>
                      #{String(idx + 1).padStart(2, '0')} · {optionTitle}
                    </option>
                  );
                })}
              </select>
            </div>
            <div className="min-w-0">
              <FieldLabel label="相对偏移" />
              <NumericField
                value={item.anchor_offset_sec}
                min={-60}
                max={300}
                step={0.05}
                decimals={2}
                unit="s"
                title="支持负值抢拍"
                ariaLabel="锚定相对偏移秒数"
                onCommit={(nextOffset) => {
                  const targetLay = item.anchor_clip_id ? layout.by_id[item.anchor_clip_id] : null;
                  const nextStart = targetLay
                    ? round3(Math.max(0, targetLay.start_sec + nextOffset))
                    : item.start_sec;
                  onUpdateAnchor({
                    start_sec: nextStart,
                    anchor_clip_id: item.anchor_clip_id,
                    anchor_offset_sec: round3(nextOffset),
                  });
                }}
              />
            </div>
          </div>
        )}
      </div>
    );
  };

  const renderVideoInspector = () => {
    if (!selectedVideo) return null;
    const clip = selectedVideo;
    const idx = selectedVideoIdx;
    const lay = layout.by_id[clip.clip_id];
    const info = resolveMedia(clip.node_id);
    const isImage = clip.media_type === 'image' || info?.modality === 'image';
    const srcDur = isImage ? null : (clip.source_duration_sec ?? info?.durationSec ?? null);
    const imgDur = clamp(
      clip.out_sec - clip.in_sec,
      TIMELINE_LIMITS.IMAGE_DURATION[0],
      TIMELINE_LIMITS.IMAGE_DURATION[1],
    );
    const curMotion: TimelineImageMotion = clip.motion ?? 'ken_burns_in';
    const canSplitHere = lay && !splitWarning;

    return (
      <div className="space-y-3">
        <div className="flex items-center justify-between gap-2">
          <div className="flex items-center gap-1.5">
            <Badge tone="accent">
              {isImage ? <ImageIcon className="h-3 w-3" /> : <Film className="h-3 w-3" />}
              {isImage ? '图片' : '镜头'} #{String(idx + 1).padStart(2, '0')}
            </Badge>
            {lay && (
              <span className="font-mono text-[11px] text-fg-faint tabular-nums">
                {formatTimecode(lay.start_sec)} – {formatTimecode(lay.end_sec)}
              </span>
            )}
          </div>
          <Button
            size="sm"
            variant="ghost"
            disabled={spec.video_clips.length <= 1}
            onClick={() => runAction((s) => removeSelected(s, { kind: 'video', id: clip.clip_id }))}
            icon={<Trash2 className="h-3.5 w-3.5 text-danger" />}
            title={spec.video_clips.length <= 1 ? '至少保留 1 个镜头' : '移除此镜头'}
            className="!h-6 !px-2 !text-[11px] text-danger"
          >
            移除
          </Button>
        </div>

        <TimelineSource clip={clip} />
        {renderStatusBanner(clip.clip_id)}

        <div>
          <FieldLabel label={isImage ? '画面标题' : '镜头标题'} />
          <Input
            value={clip.title}
            onChange={(e) =>
              runAction(
                (s) => ({ spec: updateVideoClip(s, clip.clip_id, { title: e.target.value }) }),
                { coalesceKey: `vtitle:${clip.clip_id}` },
              )
            }
            placeholder={isImage ? `画面 ${idx + 1}` : `镜头 ${idx + 1}`}
            className="!h-7 !text-[12px]"
          />
        </div>

        {isImage ? (
          <>
            <div className="space-y-2 rounded-[10px] border border-line bg-control/35 p-2.5">
              <FieldLabel label="停留时长" hint="0.4s ~ 30s" />
              {clip.hold_sec > 0 && (
                <p className="text-[11px] text-fg-muted">
                  另有 {clip.hold_sec} 秒尾部延长。手动设置停留时长会取消延长。
                </p>
              )}
              <div className="grid grid-cols-[1fr_76px] items-center gap-2">
                <Slider
                  min={TIMELINE_LIMITS.IMAGE_DURATION[0]}
                  max={TIMELINE_LIMITS.IMAGE_DURATION[1]}
                  step={0.1}
                  value={imgDur}
                  ariaLabel="图片停留时长"
                  onChange={(v) =>
                    runAction(
                      (s) => ({
                        spec: updateVideoClip(s, clip.clip_id, {
                          media_type: 'image',
                          in_sec: 0,
                          out_sec: round2(v),
                          hold_sec: 0,
                        }),
                      }),
                      { coalesceKey: `idur:${clip.clip_id}` },
                    )
                  }
                />
                <NumericField
                  value={imgDur}
                  min={TIMELINE_LIMITS.IMAGE_DURATION[0]}
                  max={TIMELINE_LIMITS.IMAGE_DURATION[1]}
                  step={0.1}
                  decimals={1}
                  unit="s"
                  ariaLabel="图片停留时长秒数"
                  onCommit={(v) =>
                    runAction((s) => ({
                      spec: updateVideoClip(s, clip.clip_id, {
                        media_type: 'image',
                        in_sec: 0,
                        out_sec: round2(v),
                        hold_sec: 0,
                      }),
                    }))
                  }
                />
              </div>
              <div className="flex flex-wrap gap-1 pt-0.5">
                {[1.5, 2, 3, 5, 8, 10].map((sec) => (
                  <button
                    key={sec}
                    type="button"
                    onClick={() =>
                      runAction((s) => ({
                        spec: updateVideoClip(s, clip.clip_id, {
                          media_type: 'image',
                          in_sec: 0,
                          out_sec: sec,
                          hold_sec: 0,
                        }),
                      }))
                    }
                    className={`rounded-[6px] border px-2 py-0.5 font-mono text-[11px] tabular-nums transition-colors cursor-pointer ${
                      Math.abs(imgDur - sec) < 0.05
                        ? 'border-accent/45 bg-accent-soft text-accent'
                        : 'border-line bg-panel text-fg-muted hover:text-fg'
                    }`}
                  >
                    {sec}s
                  </button>
                ))}
              </div>
            </div>

            <div className="space-y-1.5 rounded-[10px] border border-line bg-control/35 p-2.5">
              <FieldLabel label="画面动效" hint="Ken Burns" />
              <div className="grid grid-cols-3 gap-1">
                {IMAGE_MOTION_OPTIONS.map((opt) => {
                  const sel = curMotion === opt.value;
                  return (
                    <button
                      key={opt.value}
                      type="button"
                      title={opt.hint}
                      onClick={() =>
                        runAction((s) => ({
                          spec: updateVideoClip(s, clip.clip_id, {
                            media_type: 'image',
                            motion: opt.value,
                          }),
                        }))
                      }
                      className={`rounded-[7px] border px-2 py-1 text-center text-[11px] font-medium transition-colors cursor-pointer ${
                        sel
                          ? 'border-accent/50 bg-accent-soft text-accent'
                          : 'border-line bg-panel text-fg-muted hover:text-fg'
                      }`}
                    >
                      {opt.label}
                    </button>
                  );
                })}
              </div>
            </div>
          </>
        ) : (
          <>
            <div className="grid grid-cols-3 gap-2">
              <div>
                <FieldLabel label="入点 in" />
                <NumericField
                  value={clip.in_sec}
                  min={0}
                  max={Math.max(0, clip.out_sec - TIMELINE_LIMITS.MIN_SOURCE_SPAN)}
                  step={0.1}
                  unit="s"
                  ariaLabel="视频入点秒数"
                  onCommit={(v) =>
                    runAction((s) => ({ spec: updateVideoClip(s, clip.clip_id, { in_sec: v }) }))
                  }
                />
              </div>
              <div>
                <FieldLabel label="出点 out" hint={srcDur ? `/${formatSec(srcDur)}` : undefined} />
                <NumericField
                  value={clip.out_sec}
                  min={clip.in_sec + TIMELINE_LIMITS.MIN_SOURCE_SPAN}
                  max={srcDur && srcDur > 0 ? srcDur : 600}
                  step={0.1}
                  unit="s"
                  ariaLabel="视频出点秒数"
                  onCommit={(v) =>
                    runAction((s) => ({ spec: updateVideoClip(s, clip.clip_id, { out_sec: v }) }))
                  }
                />
              </div>
              <div>
                <FieldLabel label="尾帧定格" />
                <NumericField
                  value={clip.hold_sec}
                  min={TIMELINE_LIMITS.HOLD[0]}
                  max={TIMELINE_LIMITS.HOLD[1]}
                  step={0.1}
                  unit="s"
                  ariaLabel="尾帧定格秒数"
                  onCommit={(v) =>
                    runAction((s) => ({ spec: updateVideoClip(s, clip.clip_id, { hold_sec: v }) }))
                  }
                />
              </div>
            </div>

            <div className="space-y-1.5 rounded-[10px] border border-line bg-control/35 p-2.5">
              <div className="flex items-center justify-between text-[11px]">
                <span className="font-medium text-fg-muted">播放倍速</span>
                <span className="font-mono text-fg tabular-nums">
                  {round2(clip.speed)}x · 有效 {formatSec(lay?.effective_duration_sec ?? 0)}
                </span>
              </div>
              <Slider
                min={TIMELINE_LIMITS.SPEED[0]}
                max={TIMELINE_LIMITS.SPEED[1]}
                step={0.05}
                value={clip.speed}
                ariaLabel="镜头倍速"
                onChange={(v) =>
                  runAction(
                    (s) => ({ spec: updateVideoClip(s, clip.clip_id, { speed: round2(v) }) }),
                    { coalesceKey: `vspeed:${clip.clip_id}` },
                  )
                }
              />
              <div className="flex flex-wrap gap-1 pt-0.5">
                {[0.5, 0.75, 1, 1.25, 1.5, 2].map((sp) => (
                  <button
                    key={sp}
                    type="button"
                    onClick={() =>
                      runAction((s) => ({ spec: updateVideoClip(s, clip.clip_id, { speed: sp }) }))
                    }
                    className={`rounded-[6px] border px-2 py-0.5 font-mono text-[11px] tabular-nums transition-colors cursor-pointer ${
                      Math.abs(clip.speed - sp) < 0.02
                        ? 'border-accent/45 bg-accent-soft text-accent'
                        : 'border-line bg-panel text-fg-muted hover:text-fg'
                    }`}
                  >
                    {sp}x
                  </button>
                ))}
              </div>
            </div>

            {/* Video Motion & Jump-Cut Zoom (`Canvas-5`: scale / pos_x / pos_y) */}
            {(() => {
              const curVideoMotion: TimelineImageMotion = clip.motion ?? 'none';
              const curScale = clamp(
                typeof clip.scale === 'number' && Number.isFinite(clip.scale) ? clip.scale : 1,
                TIMELINE_LIMITS.VIDEO_SCALE[0],
                TIMELINE_LIMITS.VIDEO_SCALE[1],
              );
              const curPosX = clamp(
                typeof clip.pos_x === 'number' && Number.isFinite(clip.pos_x) ? clip.pos_x : 0,
                TIMELINE_LIMITS.VIDEO_POS_OFFSET[0],
                TIMELINE_LIMITS.VIDEO_POS_OFFSET[1],
              );
              const curPosY = clamp(
                typeof clip.pos_y === 'number' && Number.isFinite(clip.pos_y) ? clip.pos_y : 0,
                TIMELINE_LIMITS.VIDEO_POS_OFFSET[0],
                TIMELINE_LIMITS.VIDEO_POS_OFFSET[1],
              );
              const showFramingOffsets = curScale > 1.01;

              return (
                <div className="space-y-2.5 rounded-[10px] border border-line bg-control/35 p-2.5">
                  <div>
                    <FieldLabel label="镜头画面动效" hint="FFmpeg 实时同步" />
                    <select
                      value={curVideoMotion}
                      onChange={(e) =>
                        runAction((s) => ({
                          spec: updateVideoClip(s, clip.clip_id, {
                            motion: e.target.value as TimelineImageMotion,
                          }),
                        }))
                      }
                      aria-label="镜头画面动效"
                      className="h-7 w-full rounded-[8px] border border-line bg-control/65 px-2 text-[12px] text-fg outline-none focus:border-accent/65"
                    >
                      <option value="none">静止 · 保持原视频运镜</option>
                      {IMAGE_MOTION_OPTIONS.filter((opt) => opt.value !== 'none').map((opt) => (
                        <option key={opt.value} value={opt.value}>
                          {opt.label} · {opt.hint}
                        </option>
                      ))}
                    </select>
                  </div>

                  <div className="space-y-1.5 border-t border-line/70 pt-2">
                    <div className="flex items-center justify-between text-[11px]">
                      <span className="font-medium text-fg-muted">画面缩放 / 跳切推近</span>
                      <span className="font-mono text-fg tabular-nums">
                        {curScale.toFixed(2)}x
                      </span>
                    </div>
                    <div className="grid grid-cols-[1fr_76px] items-center gap-2">
                      <Slider
                        min={TIMELINE_LIMITS.VIDEO_SCALE[0]}
                        max={TIMELINE_LIMITS.VIDEO_SCALE[1]}
                        step={0.01}
                        value={curScale}
                        ariaLabel="镜头画面缩放倍数"
                        onChange={(v) => {
                          const nextScale = round2(
                            clamp(v, TIMELINE_LIMITS.VIDEO_SCALE[0], TIMELINE_LIMITS.VIDEO_SCALE[1]),
                          );
                          runAction(
                            (s) => ({
                              spec: updateVideoClip(s, clip.clip_id, {
                                scale: nextScale,
                                ...(nextScale <= 1.01 ? { pos_x: 0, pos_y: 0 } : {}),
                              }),
                            }),
                            { coalesceKey: `vscale:${clip.clip_id}` },
                          );
                        }}
                      />
                      <NumericField
                        value={curScale}
                        min={TIMELINE_LIMITS.VIDEO_SCALE[0]}
                        max={TIMELINE_LIMITS.VIDEO_SCALE[1]}
                        step={0.05}
                        decimals={2}
                        unit="x"
                        ariaLabel="画面缩放数值"
                        onCommit={(v) => {
                          const nextScale = round2(
                            clamp(v, TIMELINE_LIMITS.VIDEO_SCALE[0], TIMELINE_LIMITS.VIDEO_SCALE[1]),
                          );
                          runAction((s) => ({
                            spec: updateVideoClip(s, clip.clip_id, {
                              scale: nextScale,
                              ...(nextScale <= 1.01 ? { pos_x: 0, pos_y: 0 } : {}),
                            }),
                          }));
                        }}
                      />
                    </div>
                    <div className="flex flex-wrap gap-1 pt-0.5">
                      {(
                        [
                          { scale: 1.0, label: '1.0x 原画' },
                          { scale: 1.22, label: '1.22x 跳切推近' },
                          { scale: 1.35, label: '1.35x 特写' },
                        ] as const
                      ).map((preset) => {
                        const active = Math.abs(curScale - preset.scale) < 0.015;
                        return (
                          <button
                            key={preset.label}
                            type="button"
                            onClick={() =>
                              runAction((s) => ({
                                spec: updateVideoClip(s, clip.clip_id, {
                                  scale: preset.scale,
                                  ...(preset.scale <= 1.01 ? { pos_x: 0, pos_y: 0 } : {}),
                                }),
                              }))
                            }
                            className={`rounded-[6px] border px-2 py-0.5 text-[11px] font-medium tabular-nums transition-colors cursor-pointer ${
                              active
                                ? 'border-accent/45 bg-accent-soft text-accent'
                                : 'border-line bg-panel text-fg-muted hover:text-fg'
                            }`}
                          >
                            {preset.label}
                          </button>
                        );
                      })}
                    </div>
                  </div>

                  {showFramingOffsets && (
                    <div className="space-y-2 border-t border-line/70 pt-2">
                      <div className="flex items-center justify-between text-[11px]">
                        <span className="font-medium text-fg-muted">构图偏移</span>
                        {(Math.abs(curPosX) > 0.01 || Math.abs(curPosY) > 0.01) && (
                          <button
                            type="button"
                            onClick={() =>
                              runAction((s) => ({
                                spec: updateVideoClip(s, clip.clip_id, { pos_x: 0, pos_y: 0 }),
                              }))
                            }
                            className="text-[10px] font-medium text-accent hover:underline cursor-pointer"
                          >
                            重置居中
                          </button>
                        )}
                      </div>

                      <div className="space-y-1">
                        <div className="flex items-center justify-between text-[10px] text-fg-faint">
                          <span>垂直偏移 pos_y（负值偏上 · 正值偏下）</span>
                          <span className="font-mono text-fg tabular-nums">
                            {curPosY >= 0 ? `+${curPosY.toFixed(2)}` : curPosY.toFixed(2)}
                          </span>
                        </div>
                        <Slider
                          min={TIMELINE_LIMITS.VIDEO_POS_OFFSET[0]}
                          max={TIMELINE_LIMITS.VIDEO_POS_OFFSET[1]}
                          step={0.05}
                          value={curPosY}
                          ariaLabel="垂直构图偏移 pos_y"
                          onChange={(v) =>
                            runAction(
                              (s) => ({
                                spec: updateVideoClip(s, clip.clip_id, { pos_y: round2(v) }),
                              }),
                              { coalesceKey: `vposy:${clip.clip_id}` },
                            )
                          }
                        />
                      </div>

                      <div className="space-y-1">
                        <div className="flex items-center justify-between text-[10px] text-fg-faint">
                          <span>水平偏移 pos_x（负值偏左 · 正值偏右）</span>
                          <span className="font-mono text-fg tabular-nums">
                            {curPosX >= 0 ? `+${curPosX.toFixed(2)}` : curPosX.toFixed(2)}
                          </span>
                        </div>
                        <Slider
                          min={TIMELINE_LIMITS.VIDEO_POS_OFFSET[0]}
                          max={TIMELINE_LIMITS.VIDEO_POS_OFFSET[1]}
                          step={0.05}
                          value={curPosX}
                          ariaLabel="水平构图偏移 pos_x"
                          onChange={(v) =>
                            runAction(
                              (s) => ({
                                spec: updateVideoClip(s, clip.clip_id, { pos_x: round2(v) }),
                              }),
                              { coalesceKey: `vposx:${clip.clip_id}` },
                            )
                          }
                        />
                      </div>
                    </div>
                  )}
                </div>
              );
            })()}

            {/* Original Clip Audio */}
            <div className="space-y-1.5 rounded-[10px] border border-line bg-control/35 p-2.5">
              <div className="flex items-center justify-between">
                <span className="inline-flex items-center gap-1.5 text-[12px] font-medium text-fg">
                  {clip.muted ? (
                    <VolumeX className="h-3.5 w-3.5 text-fg-faint" />
                  ) : (
                    <Volume2 className="h-3.5 w-3.5 text-accent" />
                  )}
                  镜头原声
                </span>
                <div className="flex items-center gap-1.5 text-[11px] text-fg-muted">
                  <span>静音</span>
                  <Switch
                    size="sm"
                    checked={clip.muted}
                    ariaLabel="静音镜头原声"
                    onChange={(muted) =>
                      runAction((s) => ({ spec: updateVideoClip(s, clip.clip_id, { muted }) }))
                    }
                  />
                </div>
              </div>
              {!clip.muted && (
                <div className="grid grid-cols-[1fr_76px] items-center gap-2 pt-0.5">
                  <Slider
                    min={TIMELINE_LIMITS.VOLUME_DB[0]}
                    max={TIMELINE_LIMITS.VOLUME_DB[1]}
                    step={0.5}
                    value={clip.volume_db}
                    ariaLabel="镜头原声音量 dB"
                    onChange={(v) =>
                      runAction(
                        (s) => ({ spec: updateVideoClip(s, clip.clip_id, { volume_db: v }) }),
                        { coalesceKey: `vvol:${clip.clip_id}` },
                      )
                    }
                  />
                  <NumericField
                    value={clip.volume_db}
                    min={TIMELINE_LIMITS.VOLUME_DB[0]}
                    max={TIMELINE_LIMITS.VOLUME_DB[1]}
                    step={0.5}
                    decimals={1}
                    unit="dB"
                    ariaLabel="镜头音量 dB"
                    onCommit={(v) =>
                      runAction((s) => ({ spec: updateVideoClip(s, clip.clip_id, { volume_db: v }) }))
                    }
                  />
                </div>
              )}
            </div>
          </>
        )}

        {/* Incoming Transition */}
        <div className="space-y-2 rounded-[10px] border border-line bg-control/35 p-2.5">
          <FieldLabel
            label="入场转场"
            hint={idx > 0 && lay?.transition_sec ? `实际 ${round2(lay.transition_sec)}s` : undefined}
          />
          {idx === 0 ? (
            <div className="text-[11px] text-fg-faint">首镜位于片头，无需入场转场</div>
          ) : (
            <>
              <div className="grid grid-cols-2 gap-1">
                {TRANSITION_OPTIONS.map((opt) => {
                  const sel = clip.transition_in.type === opt.value;
                  return (
                    <button
                      key={opt.value}
                      type="button"
                      title={opt.hint}
                      onClick={() =>
                        runAction((s) => ({
                          spec: setTransition(
                            s,
                            clip.clip_id,
                            opt.value as TimelineTransitionType,
                          ),
                        }))
                      }
                      className={`rounded-[7px] border px-2 py-1 text-left text-[11px] font-medium transition-colors cursor-pointer ${
                        sel
                          ? 'border-accent/50 bg-accent-soft text-accent'
                          : 'border-line bg-panel text-fg-muted hover:text-fg'
                      }`}
                    >
                      {opt.label}
                    </button>
                  );
                })}
              </div>
              {clip.transition_in.type !== 'none' && (
                <div>
                  <FieldLabel label="转场时长" />
                  <div className="grid grid-cols-[1fr_72px] items-center gap-2">
                    <Slider
                      min={0.1}
                      max={1.5}
                      step={0.05}
                      value={clamp(clip.transition_in.duration_sec || 0.5, 0.1, 1.5)}
                      ariaLabel="转场时长"
                      onChange={(v) =>
                        runAction(
                          (s) => ({
                            spec: setTransition(s, clip.clip_id, clip.transition_in.type, v),
                          }),
                          { coalesceKey: `vtr:${clip.clip_id}` },
                        )
                      }
                    />
                    <NumericField
                      value={clip.transition_in.duration_sec || 0.5}
                      min={0.1}
                      max={1.5}
                      step={0.05}
                      unit="s"
                      ariaLabel="转场秒数"
                      onCommit={(v) =>
                        runAction((s) => ({
                          spec: setTransition(s, clip.clip_id, clip.transition_in.type, v),
                        }))
                      }
                    />
                  </div>
                </div>
              )}
            </>
          )}
        </div>

        <Button
          size="sm"
          className="w-full"
          disabled={!canSplitHere}
          onClick={() =>
            runAction((s) => splitAtPlayhead(s, clip.clip_id, playback.getTime()))
          }
          icon={<Scissors className="h-3.5 w-3.5" />}
          title={splitWarning ?? '在当前播放头处将此镜头一分为二'}
        >
          在播放头处切分此镜头 (S)
        </Button>
        {lay && (
          <Button size="sm" className="w-full" variant="ghost"
            onClick={() => { playback.pause(); playback.seek(lay.start_sec); }}>
            定位到镜头起点 · {formatTimecode(lay.start_sec)}
          </Button>
        )}
      </div>
    );
  };

  const renderAudioInspector = (kind: 'voice' | 'sfx') => {
    const clip = kind === 'voice' ? selectedVoice : selectedSfx;
    if (!clip) return null;
    const info = clip.node_id ? resolveMedia(clip.node_id) : null;
    const srcDur = clip.source_duration_sec ?? info?.durationSec ?? null;
    const dur = audioClipDuration(clip);

    const patchClip = (patch: Record<string, unknown>, coalesceKey?: string) => {
      runAction(
        (s) => ({ spec: updateAudioClip(s, kind, clip.clip_id, patch) }),
        coalesceKey ? { coalesceKey } : undefined,
      );
    };

    return (
      <div className="space-y-3">
        <div className="flex items-center justify-between gap-2">
          <Badge tone={kind === 'voice' ? 'ok' : 'warn'}>
            {kind === 'voice' ? <Mic className="h-3 w-3" /> : <Sparkles className="h-3 w-3" />}
            {kind === 'voice' ? 'A1 配音片段' : 'A2 音效片段'}
          </Badge>
          <Button
            size="sm"
            variant="ghost"
            onClick={() => runAction((s) => removeSelected(s, { kind, id: clip.clip_id }))}
            icon={<Trash2 className="h-3.5 w-3.5 text-danger" />}
            className="!h-6 !px-2 !text-[11px] text-danger"
          >
            移除
          </Button>
        </div>

        <TimelineSource clip={clip} />
        {(!('source_type' in clip) || clip.source_type === 'canvas_node') && renderStatusBanner(clip.clip_id)}

        <div>
          <FieldLabel label="片段名称" />
          <Input
            value={clip.title}
            onChange={(e) => patchClip({ title: e.target.value }, `atitle:${clip.clip_id}`)}
            className="!h-7 !text-[12px]"
          />
        </div>

        <div className={kind === 'sfx' ? 'grid grid-cols-2 gap-2' : ''}>
          <div>
            <FieldLabel label="时间轴起点" hint={`时长 ${formatSec(dur)}`} />
            <NumericField
              value={clip.start_sec}
              min={0}
              max={TIMELINE_LIMITS.MAX_TOTAL_SEC}
              step={0.05}
              unit="s"
              ariaLabel="时间轴起点秒数"
              onCommit={(v) => {
                const start = round3(Math.max(0, v));
                const targetLay = clip.anchor_clip_id ? layout.by_id[clip.anchor_clip_id] : null;
                if (targetLay) {
                  patchClip({
                    start_sec: start,
                    anchor_offset_sec: round3(start - targetLay.start_sec),
                  });
                } else {
                  patchClip({ start_sec: start });
                }
              }}
            />
          </div>
          {kind === 'sfx' && selectedSfx && (
            <div>
              <FieldLabel label="音效泳道" />
              <select
                value={selectedSfx.lane}
                onChange={(e) => patchClip({ lane: Number(e.target.value) })}
                aria-label="音效泳道"
                className="h-7 w-full rounded-[8px] border border-line bg-control/65 px-2 text-[12px] text-fg outline-none focus:border-accent/65"
              >
                {[0, 1, 2, 3].map((ln) => (
                  <option key={ln} value={ln}>
                    泳道 L{ln + 1}
                  </option>
                ))}
              </select>
            </div>
          )}
        </div>

        {renderAnchorSection(clip, (patch) => patchClip(patch))}

        <div className="grid grid-cols-2 gap-2">
          <div>
            <FieldLabel label="素材入点 in" />
            <NumericField
              value={clip.in_sec}
              min={0}
              max={Math.max(0, clip.out_sec - TIMELINE_LIMITS.MIN_SOURCE_SPAN)}
              step={0.05}
              unit="s"
              ariaLabel="音频入点秒数"
              onCommit={(v) => patchClip({ in_sec: v })}
            />
          </div>
          <div>
            <FieldLabel label="素材出点 out" hint={srcDur ? `/${formatSec(srcDur)}` : undefined} />
            <NumericField
              value={clip.out_sec}
              min={clip.in_sec + TIMELINE_LIMITS.MIN_SOURCE_SPAN}
              max={srcDur && srcDur > 0 ? srcDur : 600}
              step={0.05}
              unit="s"
              ariaLabel="音频出点秒数"
              onCommit={(v) => patchClip({ out_sec: v })}
            />
          </div>
        </div>

        <div className="space-y-2 rounded-[10px] border border-line bg-control/35 p-2.5">
          <div className="flex items-center justify-between">
            <span className="text-[12px] font-medium text-fg">音量与淡入淡出</span>
            <div className="flex items-center gap-1.5 text-[11px] text-fg-muted">
              <span>静音</span>
              <Switch
                size="sm"
                checked={clip.muted}
                ariaLabel="静音片段"
                onChange={(muted) => patchClip({ muted })}
              />
            </div>
          </div>
          <div className="grid grid-cols-[1fr_76px] items-center gap-2">
            <Slider
              min={TIMELINE_LIMITS.VOLUME_DB[0]}
              max={TIMELINE_LIMITS.VOLUME_DB[1]}
              step={0.5}
              value={clip.volume_db}
              disabled={clip.muted}
              ariaLabel="片段音量"
              onChange={(v) => patchClip({ volume_db: v }, `avol:${clip.clip_id}`)}
            />
            <NumericField
              value={clip.volume_db}
              min={TIMELINE_LIMITS.VOLUME_DB[0]}
              max={TIMELINE_LIMITS.VOLUME_DB[1]}
              step={0.5}
              decimals={1}
              unit="dB"
              disabled={clip.muted}
              ariaLabel="片段音量 dB"
              onCommit={(v) => patchClip({ volume_db: v })}
            />
          </div>
          <div className="grid grid-cols-2 gap-2 pt-0.5">
            <div>
              <FieldLabel label="淡入" />
              <NumericField
                value={clip.fade_in_sec}
                min={0}
                max={TIMELINE_LIMITS.FADE[1]}
                step={0.05}
                unit="s"
                ariaLabel="淡入秒数"
                onCommit={(v) => patchClip({ fade_in_sec: v })}
              />
            </div>
            <div>
              <FieldLabel label="淡出" />
              <NumericField
                value={clip.fade_out_sec}
                min={0}
                max={TIMELINE_LIMITS.FADE[1]}
                step={0.05}
                unit="s"
                ariaLabel="淡出秒数"
                onCommit={(v) => patchClip({ fade_out_sec: v })}
              />
            </div>
          </div>
        </div>
      </div>
    );
  };

  const renderBgmInspector = () => {
    if (!selectedBgm) return null;
    const bgm = selectedBgm;
    const patchBgm = (patch: Partial<typeof bgm>, coalesceKey?: string) => {
      runAction(
        (s) => (s.bgm ? { spec: { ...s, bgm: { ...s.bgm, ...patch } } } : { spec: s }),
        coalesceKey ? { coalesceKey } : undefined,
      );
    };

    return (
      <div className="space-y-3">
        <div className="flex items-center justify-between gap-2">
          <Badge tone="info">
            <Music className="h-3 w-3" />
            A3 背景配乐
          </Badge>
          <Button
            size="sm"
            variant="ghost"
            onClick={() => runAction((s) => removeSelected(s, { kind: 'bgm' }))}
            icon={<Trash2 className="h-3.5 w-3.5 text-danger" />}
            className="!h-6 !px-2 !text-[11px] text-danger"
          >
            清除配乐
          </Button>
        </div>

        <TimelineSource clip={bgm} />
        {bgm.source_type === 'canvas_node' && renderStatusBanner('bgm')}

        <div>
          <FieldLabel label="配乐名称" />
          <Input
            value={bgm.title}
            onChange={(e) => patchBgm({ title: e.target.value }, 'bgm:title')}
            className="!h-7 !text-[12px]"
          />
        </div>

        <div className="space-y-2 rounded-[10px] border border-line bg-control/35 p-2.5">
          <div className="flex items-center justify-between">
            <span className="text-[12px] font-medium text-fg">配乐音量</span>
            <div className="flex items-center gap-1.5 text-[11px] text-fg-muted">
              <span>静音</span>
              <Switch
                size="sm"
                checked={bgm.muted}
                ariaLabel="静音配乐"
                onChange={(muted) => patchBgm({ muted })}
              />
            </div>
          </div>
          <div className="grid grid-cols-[1fr_76px] items-center gap-2">
            <Slider
              min={TIMELINE_LIMITS.VOLUME_DB[0]}
              max={TIMELINE_LIMITS.VOLUME_DB[1]}
              step={0.5}
              value={bgm.volume_db}
              disabled={bgm.muted}
              ariaLabel="配乐音量"
              onChange={(v) => patchBgm({ volume_db: v }, 'bgm:vol')}
            />
            <NumericField
              value={bgm.volume_db}
              min={TIMELINE_LIMITS.VOLUME_DB[0]}
              max={TIMELINE_LIMITS.VOLUME_DB[1]}
              step={0.5}
              decimals={1}
              unit="dB"
              disabled={bgm.muted}
              ariaLabel="配乐音量 dB"
              onCommit={(v) => patchBgm({ volume_db: v })}
            />
          </div>
          {spec.voice_clips.length > 0 && bgm.volume_db > -10 && (
            <div className="text-[11px] text-warn">
              有配音时，配乐建议设为 −18 至 −14 dB
            </div>
          )}
        </div>

        <div className="grid grid-cols-3 gap-2">
          <div>
            <FieldLabel label="音乐入点" />
            <NumericField
              value={bgm.in_sec}
              min={0}
              max={600}
              step={0.1}
              unit="s"
              ariaLabel="配乐入点秒数"
              onCommit={(v) => patchBgm({ in_sec: v })}
            />
          </div>
          <div>
            <FieldLabel label="片头淡入" />
            <NumericField
              value={bgm.fade_in_sec}
              min={0}
              max={TIMELINE_LIMITS.FADE[1]}
              step={0.1}
              unit="s"
              ariaLabel="配乐淡入秒数"
              onCommit={(v) => patchBgm({ fade_in_sec: v })}
            />
          </div>
          <div>
            <FieldLabel label="片尾淡出" />
            <NumericField
              value={bgm.fade_out_sec}
              min={0}
              max={TIMELINE_LIMITS.FADE[1]}
              step={0.1}
              unit="s"
              ariaLabel="配乐淡出秒数"
              onCommit={(v) => patchBgm({ fade_out_sec: v })}
            />
          </div>
        </div>

        <div className="space-y-2 rounded-[10px] border border-line bg-control/35 p-2.5">
          <div className="flex items-center justify-between gap-2">
            <span className="inline-flex items-center gap-1 text-[12px] font-medium text-fg">
              <span>对白智能闪避 (Ducking)</span>
              <HelpTip label="有人声时自动侧链压缩压低配乐" ariaLabel="对白智能闪避说明" />
            </span>
            <Switch
              size="sm"
              checked={bgm.ducking}
              ariaLabel="对白智能闪避"
              onChange={(ducking) => patchBgm({ ducking })}
            />
          </div>
          <div className="flex items-center justify-between gap-2 border-t border-line pt-2">
            <span className="text-[12px] font-medium text-fg">循环铺满全片</span>
            <Switch
              size="sm"
              checked={bgm.loop}
              ariaLabel="循环铺满全片"
              onChange={(loop) => patchBgm({ loop })}
            />
          </div>
        </div>
      </div>
    );
  };

  const renderCueInspector = () => {
    if (!selectedCue) return null;
    const cue = selectedCue;
    const preset = spec.subtitle?.style_preset ?? 'cinema_clean';

    const patchCueItem = (
      patch: Partial<{
        start_sec: number;
        end_sec: number;
        text: string;
        anchor_clip_id: string | null;
        anchor_offset_sec: number;
      }>,
      coalesceKey?: string,
    ) => {
      runAction(
        (s) => ({ spec: updateCue(s, cue.id, patch) }),
        coalesceKey ? { coalesceKey } : undefined,
      );
    };

    return (
      <div className="space-y-3">
        <div className="flex items-center justify-between gap-2">
          <Badge tone="accent">
            <Captions className="h-3 w-3" />
            T1 字幕条
          </Badge>
          <div className="flex items-center gap-1">
            <Button
              size="sm"
              variant="ghost"
              onClick={() => runAction((s) => addCueAt(s, layout, cue.end_sec + 0.1, '新字幕'))}
              icon={<Plus className="h-3.5 w-3.5" />}
              className="!h-6 !px-2 !text-[11px]"
            >
              下一条
            </Button>
            <Button
              size="sm"
              variant="ghost"
              onClick={() => runAction((s) => removeSelected(s, { kind: 'cue', id: cue.id }))}
              icon={<Trash2 className="h-3.5 w-3.5 text-danger" />}
              className="!h-6 !px-2 !text-[11px] text-danger"
            >
              删除
            </Button>
          </div>
        </div>

        <div>
          <FieldLabel label="字幕内容" hint={`${Array.from(cue.text).length}/500`} />
          <Textarea
            rows={2}
            value={cue.text}
            onChange={(e) => {
              if (Array.from(e.target.value).length > 500) {
                notify('每条字幕最多 500 字，请分段后再输入', 'warning');
                return;
              }
              patchCueItem({ text: e.target.value }, `cuetext:${cue.id}`);
            }}
            placeholder="输入台词内容"
            className="!px-2.5 !py-1.5 !text-[12px]"
          />
        </div>

        <div className="grid grid-cols-2 gap-2">
          <div>
            <FieldLabel label="开始时间" />
            <NumericField
              value={cue.start_sec}
              min={0}
              max={TIMELINE_LIMITS.MAX_TOTAL_SEC}
              step={0.05}
              unit="s"
              ariaLabel="字幕开始秒数"
              onCommit={(v) => {
                const dur = Math.max(0.2, cue.end_sec - cue.start_sec);
                const nextStart = round3(Math.max(0, v));
                const nextEnd = cue.end_sec > nextStart + 0.1 ? cue.end_sec : round3(nextStart + dur);
                const targetLay = cue.anchor_clip_id ? layout.by_id[cue.anchor_clip_id] : null;
                patchCueItem({
                  start_sec: nextStart,
                  end_sec: nextEnd,
                  ...(targetLay
                    ? { anchor_offset_sec: round3(nextStart - targetLay.start_sec) }
                    : {}),
                });
              }}
            />
          </div>
          <div>
            <FieldLabel label="结束时间" />
            <NumericField
              value={cue.end_sec}
              min={cue.start_sec + 0.1}
              max={TIMELINE_LIMITS.MAX_TOTAL_SEC}
              step={0.05}
              unit="s"
              ariaLabel="字幕结束秒数"
              onCommit={(v) => patchCueItem({ end_sec: Math.max(cue.start_sec + 0.1, v) })}
            />
          </div>
        </div>

        {renderAnchorSection(cue, (patch) => {
          const dur = Math.max(0.1, cue.end_sec - cue.start_sec);
          const nextStart = patch.start_sec ?? cue.start_sec;
          patchCueItem({
            ...patch,
            ...(patch.start_sec !== undefined ? { end_sec: round3(nextStart + dur) } : {}),
          });
        })}

        {/* Global Subtitle Style Preset */}
        <div className="space-y-1.5 rounded-[10px] border border-line bg-control/35 p-2.5">
          <div className="flex items-center justify-between">
            <span className="text-[12px] font-medium text-fg">全片字幕样式</span>
            <div className="flex items-center gap-1.5 text-[11px] text-fg-muted">
              <span>烧录字幕</span>
              <Switch
                size="sm"
                checked={spec.subtitle?.enabled ?? true}
                ariaLabel="启用字幕烧录"
                onChange={(enabled) =>
                  runAction((s) => ({
                    spec: {
                      ...s,
                      subtitle: s.subtitle
                        ? { ...s.subtitle, enabled }
                        : { enabled, source_node_id: null, style_preset: 'cinema_clean', cues: [] },
                    },
                  }))
                }
              />
            </div>
          </div>
          <div className="grid grid-cols-2 gap-1 pt-0.5">
            {SUBTITLE_PRESET_OPTIONS.map((opt) => {
              const sel = preset === opt.value;
              return (
                <button
                  key={opt.value}
                  type="button"
                  title={opt.hint}
                  onClick={() =>
                    runAction((s) => ({
                      spec: {
                        ...s,
                        subtitle: {
                          enabled: s.subtitle?.enabled ?? true,
                          source_node_id: s.subtitle?.source_node_id ?? null,
                          style_preset: opt.value as TimelineSubtitlePreset,
                          cues: s.subtitle?.cues ?? [],
                        },
                      },
                    }))
                  }
                  className={`rounded-[7px] border px-2 py-1 text-left text-[11px] font-medium transition-colors cursor-pointer ${
                    sel
                      ? 'border-accent/50 bg-accent-soft text-accent'
                      : 'border-line bg-panel text-fg-muted hover:text-fg'
                  }`}
                >
                  {opt.label}
                </button>
              );
            })}
          </div>
        </div>
      </div>
    );
  };

  /* -------------------------- Export Tab Renderer -------------------------- */

  const renderBusy =
    renderStarting || Boolean(renderJob && !isTerminalTimelineJobStatus(renderJob.status));

  const renderExportPanel = () => {
    const overruns = audioOverruns(spec, layout.total_duration_sec);
    const saveModeOptions: { value: TimelineSaveMode; label: string; disabled?: boolean; title?: string }[] = [
      {
        value: 'update_node',
        label: '更新原节点',
        disabled: !canEdit || !state.nodeId,
        title: !canEdit
          ? '只读画布不可写回节点'
          : !state.nodeId
            ? '尚未绑定成片节点，请先保存草稿或选择「新建节点」'
            : '在当前成片工程节点追加新版本 (vN+1)',
      },
      {
        value: 'new_node',
        label: '新建节点',
        disabled: !canEdit,
        title: !canEdit ? '只读画布不可新建节点' : '在画布上新建一个成片视频节点',
      },
      {
        value: 'export_only',
        label: '仅下载',
        title: '只渲染生成 MP4 下载链接，不改动画布节点',
      },
    ];

    const audioModeOptions: { value: TimelineClipAudioMode; label: string; title: string }[] = [
      { value: 'duck', label: '智能闪避', title: '对白出现时自动压低视频原声' },
      { value: 'keep', label: '保留原声', title: '原样保留各镜头原声音量' },
      { value: 'mute', label: '全静音', title: '静音所有镜头原声，仅保留配音/音效/配乐' },
    ];

    return (
      <div className="space-y-3">
        <div>
          <FieldLabel label="成片标题" />
          <Input
            value={timelineTitle}
            onChange={(e) => setTimelineTitle(e.target.value)}
            placeholder={`${canvasTitle || '分镜'} · 成片工程`}
            className="!h-7 !text-[12px]"
          />
        </div>

        {/* Canvas Ratio & Resolution & FPS */}
        <div className="space-y-2.5 rounded-[10px] border border-line bg-control/35 p-2.5">
          <div>
            <FieldLabel label="输出画幅" hint={spec.canvas_ratio === 'auto' ? '跟随首镜画幅' : undefined} />
            <div className="flex flex-wrap gap-1">
              {CANVAS_RATIO_OPTIONS.map((r) => {
                const active = spec.canvas_ratio === r;
                return (
                  <button
                    key={r}
                    type="button"
                    onClick={() => runAction((s) => ({ spec: { ...s, canvas_ratio: r } }))}
                    className={`rounded-[6px] border px-2 py-0.5 text-[11px] font-medium tabular-nums transition-colors cursor-pointer ${
                      active
                        ? 'border-accent/45 bg-accent-soft text-accent'
                        : 'border-line bg-panel text-fg-muted hover:text-fg'
                    }`}
                  >
                    {r === 'auto' ? '自适应' : r}
                  </button>
                );
              })}
            </div>
          </div>

          <div className="grid grid-cols-[1fr_92px] gap-2">
            <div>
              <FieldLabel label="清晰度" />
              <SegmentedControl<TimelineResolution>
                kind="radio" ariaLabel="清晰度"
                size="sm"
                fullWidth
                value={spec.resolution}
                onChange={(resolution) => runAction((s) => ({ spec: { ...s, resolution } }))}
                options={[
                  { value: '720p', label: '720P' },
                  { value: '1080p', label: '1080P' },
                ]}
              />
            </div>
            <div>
              <FieldLabel label="帧率 FPS" />
              <select
                value={spec.fps}
                onChange={(e) => runAction((s) => ({ spec: { ...s, fps: Number(e.target.value) } }))}
                aria-label="输出帧率"
                className="h-6 w-full rounded-full border border-line bg-control/85 px-2.5 text-[12px] font-medium text-fg outline-none"
              >
                {TIMELINE_LIMITS.FPS_ALLOWED.map((fps) => (
                  <option key={fps} value={fps}>
                    {fps} fps
                  </option>
                ))}
              </select>
            </div>
          </div>

          <div>
            <FieldLabel label="镜头原声混合" />
            <SegmentedControl<TimelineClipAudioMode>
              kind="radio" ariaLabel="镜头原声混合"
              size="sm"
              fullWidth
              value={spec.clip_audio_mode}
              onChange={(clip_audio_mode) => runAction((s) => ({ spec: { ...s, clip_audio_mode } }))}
              options={audioModeOptions}
            />
          </div>

          <div className="flex items-center justify-between gap-2 border-t border-line pt-2">
            <span className="text-[12px] font-medium text-fg">响度标准化 (-14 LUFS)</span>
            <Switch
              size="sm"
              checked={spec.loudness_normalize}
              ariaLabel="响度标准化"
              onChange={(loudness_normalize) =>
                runAction((s) => ({ spec: { ...s, loudness_normalize } }))
              }
            />
          </div>
        </div>

        {/* Save Mode */}
        <div>
          <FieldLabel label="成片保存方式" />
          <SegmentedControl<TimelineSaveMode>
            ariaLabel="成片保存方式"
            size="sm"
            fullWidth
            value={saveMode}
            onChange={onSaveModeChange}
            options={saveModeOptions}
          />
        </div>

        {/* Offline / Updated Integrity Warnings */}
        {offlineList.length > 0 && (
          <div className="space-y-1.5 rounded-[10px] border border-danger/35 bg-danger/10 p-2.5 text-[11px] text-danger">
            <div className="flex items-center gap-1.5 font-semibold">
              <AlertTriangle className="h-3.5 w-3.5 shrink-0" />
              <span>存在 {offlineList.length} 处离线素材（渲染前需移除）</span>
            </div>
            <div className="truncate text-[11px] opacity-85">
              {offlineList.map((it) => it.label).join('、')}
            </div>
            <Button
              size="sm"
              variant="danger"
              onClick={() =>
                runAction((s) => ({
                  spec: removeOfflineItems(s, new Set(offlineList.map((i) => i.key))),
                  select: null,
                  message: '已移除离线素材',
                }))
              }
              className="!h-6 !text-[11px]"
            >
              一键移除离线片段
            </Button>
          </div>
        )}

        {Object.values(mediaStatus).includes('unknown') && (
          <p className="text-[11px] text-warn">有素材版本或片段标识待核，全部对齐将保留这些记录。</p>
        )}
        {updatedList.length > 0 && (
          <div className="flex items-center justify-between gap-2 rounded-[10px] border border-warn/35 bg-warn/10 px-2.5 py-2 text-[11px] text-warn">
            <span>{updatedList.length} 处素材已换版。预览和导出使用当前版本。</span>
            <button
              type="button"
              onClick={() => studio.requestAlignment()}
              className="shrink-0 font-semibold underline cursor-pointer"
            >
              全部对齐
            </button>
          </div>
        )}

        {overruns.length > 0 && (
          <div className="space-y-1 rounded-[10px] border border-warn/35 bg-warn/10 p-2 text-[11px] text-warn">
            <div className="font-semibold">音频超过片尾</div>
            {overruns.map(item => <div key={item.id}>{item.message}</div>)}
            <Button size="sm" variant="secondary" disabled={renderBusy}
              onClick={() => runAction(extendLastToFitAudio)}>
              延长末镜，保留完整音频
            </Button>
          </div>
        )}

        {/* Primary Render Action & Live Job Progress */}
        {renderBusy ? (
          <div className="space-y-2 rounded-[10px] border border-accent/35 bg-accent-soft/45 p-2.5">
            <div className="flex items-center justify-between text-[12px]">
              <span className="inline-flex items-center gap-1.5 font-medium text-fg">
                <Loader2 className="h-3.5 w-3.5 animate-spin text-accent" />
                {renderJob?.stage || '正在提交渲染任务…'}
              </span>
              <span className="font-mono text-[11px] font-semibold text-accent tabular-nums">
                {Math.round(renderJob?.progress ?? 0)}%
              </span>
            </div>
            <div className="h-1.5 w-full overflow-hidden rounded-full bg-control">
              <div
                style={{ width: `${clamp(renderJob?.progress ?? 6, 4, 100)}%` }}
                className="h-full rounded-full bg-accent transition-[width] duration-300"
              />
            </div>
            <div className="flex items-center justify-between text-[11px] text-fg-faint">
              <span>后台零模型费用渲染 · 关闭窗口不中断</span>
              <button
                type="button"
                onClick={onCancelRender}
                disabled={renderStarting || renderJob?.client_cancelling}
                className="font-medium text-danger hover:underline cursor-pointer"
              >
                取消渲染
              </button>
            </div>
          </div>
        ) : (
          <Button
            variant="primary"
            size="md"
            className="w-full"
            disabled={!isAuthenticated || !canvasId || spec.video_clips.length === 0 || offlineList.length > 0}
            onClick={onStartRender}
            icon={<Download className="h-4 w-4" />}
          >
            渲染导出成片 MP4（{spec.resolution.toUpperCase()}）
          </Button>
        )}

        {/* Render Result & Deterministic QC Report */}
        {renderJob?.status === 'done' && renderJob.result?.url && (
          <div className="space-y-2 rounded-[10px] border border-ok/35 bg-ok/10 p-2.5 text-[12px]">
            <div className="flex items-center justify-between gap-2">
              <span className="inline-flex items-center gap-1.5 font-semibold text-ok">
                <CheckCircle2 className="h-4 w-4 shrink-0" />
                成片已生成
              </span>
              {renderJob.result.qc?.video_output ? (
                <span className="font-mono text-[11px] text-fg-muted tabular-nums">
                  {formatVideoMeasurement(renderJob.result.qc.video_output)}
                </span>
              ) : renderJob.result.duration_sec ? (
                <span className="font-mono text-[11px] text-fg-muted tabular-nums">
                  {round2(renderJob.result.duration_sec)}s · {renderJob.result.width}×{renderJob.result.height}
                </span>
              ) : null}
            </div>

            {renderJob.result.spec_overwritten === false && renderJob.result.base_revision != null && (
              <div className="rounded-[6px] bg-panel/80 px-2 py-1 text-[11px] text-fg-muted">
                成片基于 r{renderJob.result.base_revision} 生成，已追加为历史版本，当前更新的草稿未被覆盖。
              </div>
            )}

            {renderJob.result.qc && (
              <div className="space-y-0.5 text-[11px] text-fg-muted">
                {renderJob.result.qc.video_sources?.length ? (
                  <details className="rounded-md bg-panel/75 px-2 py-1">
                    <summary className="cursor-pointer">核对源视频与导出规格</summary>
                    {renderJob.result.qc.video_sources.map((source, i) => (
                      <div key={i} className="mt-1 tabular-nums">
                        源视频 {i + 1}{source.title || source.clip_id ? ` · ${source.title || source.clip_id}` : ''} · {formatVideoMeasurement(source)}
                        {source.requested_in_sec != null && source.requested_out_sec != null &&
                          (source.requested_in_sec !== source.in_sec || source.requested_out_sec !== source.out_sec) && (
                            <div className="text-warn">原取段 {formatTimecode(source.requested_in_sec)} – {formatTimecode(source.requested_out_sec)}</div>
                          )}
                        {source.in_sec != null && source.out_sec != null && (
                          <div>实际取段 {formatTimecode(source.in_sec)} – {formatTimecode(source.out_sec)}</div>
                        )}
                      </div>
                    ))}
                    <p className="mt-1 text-fg-faint">时长来自媒体文件，未逐帧比对。</p>
                  </details>
                ) : null}
                {typeof renderJob.result.qc.clip_count_clipped === 'number' &&
                  renderJob.result.qc.clip_count_clipped > 0 && (
                    <div className="text-warn">
                      音频限幅器已自动保护 {renderJob.result.qc.clip_count_clipped} 处峰值过载
                    </div>
                  )}
                {Array.isArray(renderJob.result.qc.unexpected_silences) &&
                  renderJob.result.qc.unexpected_silences.length > 0 && (
                    <div className="text-warn">
                      自检提示：检测到 {renderJob.result.qc.unexpected_silences.length} 段超过 2s 的静音区间
                    </div>
                  )}
                {typeof renderJob.result.qc.duration_drift_sec === 'number' && (
                  <div>成片时长偏差 {renderJob.result.qc.duration_drift_sec.toFixed(3)} 秒</div>
                )}
                {renderJob.result.qc.warnings?.slice(0, 2).map((w, i) => (
                  <div key={i} className="text-warn">{w}</div>
                ))}
                {renderJob.result.qc.warnings && renderJob.result.qc.warnings.length > 2 && (
                  <details>
                    <summary className="cursor-pointer">其余 {renderJob.result.qc.warnings.length - 2} 条提示</summary>
                    {renderJob.result.qc.warnings.slice(2).map((w, i) => <div key={i}>{w}</div>)}
                  </details>
                )}
              </div>
            )}

            <div className="flex flex-wrap items-center gap-1.5 pt-0.5">
              <button
                type="button"
                disabled={downloadingMp4}
                onClick={() => void handleDownloadMp4()}
                className="inline-flex h-7 flex-1 items-center justify-center gap-1.5 rounded-full bg-cta px-3 text-[12px] font-medium text-cta-fg hover:bg-cta-hover disabled:opacity-60 cursor-pointer"
              >
                {downloadingMp4 ? (
                  <Loader2 className="h-3.5 w-3.5 animate-spin" />
                ) : (
                  <Download className="h-3.5 w-3.5" />
                )}
                {downloadingMp4 ? '下载中…' : '下载 MP4'}
              </button>
              {!retrySync && canLocate && renderJob.result.node_id && onLocateNodeOnCanvas && (
                <Button
                  size="sm"
                  onClick={() => onLocateNodeOnCanvas(renderJob.result!.node_id!)}
                  icon={<Crosshair className="h-3.5 w-3.5" />}
                >
                  画布定位
                </Button>
              )}
            </div>
          </div>
        )}

        {retrySync && renderJob === activeRender && (
          <div className="flex flex-wrap items-center justify-between gap-2 text-caption text-fg-muted" role="status">
            {copy('成片已保存，当前画布待刷新。', '成片已儲存，目前畫布待重新整理。', 'Video saved. Refresh this canvas.')}
            <Button size="sm" variant="secondary" onClick={retrySync}>
              {copy('重新同步成片', '重新同步成片', 'Refresh video')}
            </Button>
          </div>
        )}

        {renderJob?.status === 'failed' && renderJob.error && (
          <div className="rounded-[10px] border border-danger/35 bg-danger/10 px-2.5 py-2 text-[11px] text-danger">
            渲染失败：{renderJob.error}
          </div>
        )}

        {sheet && <PrintPreview sheet={sheet} onDownload={() => setDownloads(d => ({ ...d, md: sheet.documentKey }))} onClose={() => setSheet(null)} />}
        <section aria-label="交付记录" aria-live="polite" className="space-y-1 rounded-lg border border-line bg-control/50 p-2.5 text-[11px] leading-4 text-fg-muted">
          <strong className="text-fg">交付记录 · {revision}</strong>
          <p>MP4 · {renderStarting ? '正在提交' : deliveryStatus(renderJob, downloadingMp4, downloads.mp4, failures.mp4)}</p>
          <p>ZIP · {bundleStarting ? '正在提交' : deliveryStatus(bundleJob, downloadingZip, downloads.zip, failures.zip)}</p>
          <p>SRT · {exportingSrt ? '准备中' : !spec.subtitle?.cues.length ? '暂无字幕' : failures.srt === documentKey ? '失败，可重试' : downloads.srt === documentKey ? revision + ' 下载已发起' : '可导出'}</p>
          <p>分镜单 · {preparingPdf ? '生成预览中' : !spec.video_clips.length ? '暂无镜头' : downloads.md === documentKey ? revision + ' 文稿下载已发起' : '可预览、打印或下载文稿'}</p>
        </section>
        {/* Secondary Exports: SRT, FCPXML Bundle ZIP, Storyboard PDF & Markdown */}
        <div className="space-y-2 border-t border-line pt-2.5">
          <div className="flex items-center justify-between text-[11px] font-medium text-fg-muted">
            <span>工程与分镜单</span>
            <button
              type="button"
              onClick={() => setSrtImportOpen((v) => !v)}
              className="text-accent hover:underline cursor-pointer"
            >
              {srtImportOpen ? '收起导入' : '粘贴导入 SRT'}
            </button>
          </div>

          {srtImportOpen && (
            <div className="space-y-1.5 rounded-[10px] border border-line bg-control/35 p-2">
              <Textarea
                rows={3}
                value={srtDraft}
                onChange={(e) => setSrtDraft(e.target.value)}
                placeholder={'粘贴标准 SRT 字幕文本，例如：\n1\n00:00:00,200 --> 00:00:03,200\n第一句台词'}
                className="!px-2 !py-1.5 !text-[11px]"
              />
              <div className="flex justify-end gap-1.5">
                <Button size="sm" variant="ghost" onClick={() => setSrtImportOpen(false)}>
                  取消
                </Button>
                <Button
                  size="sm"
                  variant="primary"
                  disabled={!srtDraft.trim() || spec.video_clips.length === 0}
                  onClick={() => {
                    const ok = runAction((s) => {
                      let confirmation: string | undefined;
                      const cues = parseSrtToCues(
                        srtDraft,
                        layout.total_duration_sec,
                        layout,
                        collectAllIds(s),
                        notice => { confirmation = notice; },
                      );
                      if (cues.length === 0) return { error: '未能解析出有效的时间码字幕' };
                      return {
                        confirmation,
                        spec: {
                          ...s,
                          subtitle: {
                            enabled: true,
                            source_node_id: null,
                            style_preset: s.subtitle?.style_preset ?? 'cinema_clean',
                            cues,
                          },
                        },
                        select: { kind: 'cue', id: cues[0].id },
                        message: `已导入 ${cues.length} 条 SRT 字幕`,
                      };
                    });
                    if (ok) {
                      setSrtDraft('');
                      setSrtImportOpen(false);
                    }
                  }}
                >
                  解析上轨
                </Button>
              </div>
            </div>
          )}

          <div className="grid grid-cols-2 gap-1.5">
            <Button
              size="sm"
              loading={exportingSrt}
              disabled={(spec.subtitle?.cues.length ?? 0) === 0}
              onClick={() => void handleExportSrt()}
              icon={<Captions className="h-3.5 w-3.5" />}
            >
              导出 SRT 字幕
            </Button>
            <Button
              size="sm"
              loading={bundleStarting}
              disabled={!isAuthenticated || !canvasId || spec.video_clips.length === 0 || bundleBusy}
              onClick={() => void handleExportBundle()}
              icon={<Archive className="h-3.5 w-3.5" />}
              title="导出 FCPXML 1.10 + 本地化媒体 + SRT 工程包（原生兼容 DaVinci Resolve / Final Cut Pro）"
            >
              {bundleBusy ? `打包中 ${Math.round(bundleJob?.progress ?? 0)}%` : '工程包 ZIP'}
            </Button>
            <Button
              size="sm"
              loading={preparingPdf}
              disabled={spec.video_clips.length === 0}
              onClick={() => void handleExportPdf()}
              icon={<Printer className="h-3.5 w-3.5" />}
              title="生成高清图文分镜脚本打印页（可另存为 PDF）"
            >
              分镜脚本 PDF
            </Button>
            <Button
              size="sm"
              disabled={spec.video_clips.length === 0}
              onClick={handleExportMarkdown}
              icon={<FileText className="h-3.5 w-3.5" />}
            >
              分镜单 MD
            </Button>
          </div>

          {bundleBusy && bundleJob && (
            <div className="flex items-center justify-between rounded-[8px] border border-line bg-control/45 px-2.5 py-1.5 text-[11px] text-fg-muted">
              <span className="inline-flex items-center gap-1.5">
                <Loader2 className="h-3 w-3 animate-spin text-accent" />
                {bundleJob.stage || '正在打包 FCPXML 与源媒体…'}
              </span>
              <button
                type="button"
                disabled={bundleJob.client_cancelling}
                onClick={() => void requestTimelineCancel(bundleJob)}
                className="text-danger hover:underline cursor-pointer"
              >
                <X className="inline h-3 w-3" /> 取消
              </button>
            </div>
          )}

          {bundleJob?.status === 'done' && bundleJob.result?.url && (
            <div className="flex items-center justify-between rounded-[8px] border border-ok/35 bg-ok/10 px-2.5 py-1.5 text-[11px]">
              <span className="text-ok">FCPXML 工程包已就绪（Resolve / FCP）</span>
              <button
                type="button"
                disabled={downloadingZip}
                onClick={() => void handleDownloadZip()}
                className="inline-flex items-center gap-1 font-semibold text-accent hover:underline disabled:opacity-60 cursor-pointer"
              >
                {downloadingZip && <Loader2 className="h-3 w-3 animate-spin" />}
                {downloadingZip ? '下载中…' : '下载 ZIP'}
              </button>
            </div>
          )}
        </div>
      </div>
    );
  };

  const hasSelectedClip = Boolean(
    selectedVideo || selectedVoice || selectedSfx || selectedCue || selectedBgm,
  );

  return (
    <aside className="flex min-h-0 w-full flex-col overflow-hidden rounded-[12px] border border-line bg-panel">
      <div className="shrink-0 border-b border-line p-1.5">
        <SegmentedControl<InspectorTab>
          ariaLabel="时间线面板" panelId={panelId}
          size="sm"
          fullWidth
          value={tab}
          onChange={onTabChange}
          options={[
            {
              value: 'clip',
              label: '片段属性',
              icon: <SlidersHorizontal className="h-3.5 w-3.5" />,
            },
            {
              value: 'export',
              label: renderBusy ? `成片导出 (${Math.round(renderJob?.progress ?? 0)}%)` : '成片导出',
              icon: renderBusy ? (
                <Loader2 className="h-3.5 w-3.5 animate-spin text-accent" />
              ) : (
                <Download className="h-3.5 w-3.5" />
              ),
            },
          ]}
        />
      </div>

      <div id={panelId} role="tabpanel" aria-labelledby={panelId + '-' + tab}
        className="min-h-0 flex-1 overflow-y-auto p-3">
        {tab === 'export' ? (
          renderExportPanel()
        ) : hasSelectedClip ? (
          selectedVideo ? (
            renderVideoInspector()
          ) : selectedVoice ? (
            renderAudioInspector('voice')
          ) : selectedSfx ? (
            renderAudioInspector('sfx')
          ) : selectedBgm ? (
            renderBgmInspector()
          ) : (
            renderCueInspector()
          )
        ) : (
          <div className="flex h-full flex-col items-center justify-center gap-2 py-8 text-center">
            <SlidersHorizontal className="h-6 w-6 text-fg-faint" />
            <div className="text-[12px] font-medium text-fg-muted">未选中片段</div>
            <Button size="sm" onClick={() => onTabChange('export')}>
              前往成片导出
            </Button>
          </div>
        )}
      </div>
    </aside>
  );
}
