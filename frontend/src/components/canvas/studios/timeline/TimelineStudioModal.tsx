import { shortcut } from '@/lib/canvasShortcuts';
import { describeShot } from './describeShot';
import { originalClips, TimelineIntake, type Intake } from './TimelineIntake';
import { audioOverruns } from './timelineAudio';
import { SubtitleImportError } from './subtitleImport';
import { getCanvasEpoch, getCanvasSessionGeneration } from '@/store/canvasSession';
import { useTimelineJobPolling } from './useTimelineJobPolling';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import {
  AlertTriangle,
  Check,
  Clapperboard,
  CloudUpload,
  Download,
  Loader2,
  Monitor,
  Redo2,
  RefreshCw,
  Sparkles,
  Undo2,
  X,
} from 'lucide-react';
import { fetchCanvasDetail } from '@/api/workspace';
import {
  cancelTimelineRenderJobApi,
  fetchTimelineSnapshotApi,
  isTerminalTimelineJobStatus,
  isTimelineConflictError,
  startTimelineRenderApi,
  type TimelineRenderJob,
  type TimelineSaveMode,
} from '@/api/timeline';
import { Badge, Button, IconButton, Tooltip } from '@/components/ui';
import { useEscapeLayer } from '@/hooks/useEscapeLayer';
import { usePresence } from '@/hooks/usePresence';
import { LAYERS } from '@/lib/layers';
import { useAudioPlaybackStore } from '@/store/useAudioPlaybackStore';
import { useAuthStore } from '@/store/useAuthStore';
import { useCanvasStore } from '@/store/useCanvasStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import type { LumenEdge, LumenMediaNode, LumenNode } from '@/types/canvas';
import {
  buildMediaInfo,
  isCanvasTextNodeWithContent,
  isPlayableCanvasAudioNode,
  isPlayableCanvasImageNode,
  isPlayableCanvasVideoNode,
  orderVideoNodesTopologically,
  probeMediaDurationSec,
  sortNodesByPosition,
} from './canvasMedia';
import { ClipInspectorPanel, type InspectorTab } from './ClipInspectorPanel';
import { MediaBinSidebar } from './MediaBinSidebar';
import { PreviewStage } from './PreviewStage';
import type { ActionResult } from './timelineActions';
import {
  buildInitialTimelineSpec,
  clamp,
  coerceTimelineSpec,
  computeMediaRefStatus,
  formatSec,
  formatTimecode,
  mapAnchorsToTimeline,
  normalizeSpecClient,
  planInitialTimeline,
  round2,
  round3,
  computeTimelineLayout,
  validateSpecForRender,
} from './timelineMath';
import { TimelineStudioContext, type TimelineStudioContextValue } from './TimelineStudioContext';
import { TimelineTracksPanel } from './TimelineTracksPanel';
import type { TimelineMediaInfo, TimelineSpec } from './types';
import { useMediaAnchorsMap } from './useTimelineAssets';
import { useTimelinePlayback } from './useTimelinePlayback';
import { useTimelineState } from './useTimelineState';

const EMPTY_NODES: LumenNode[] = [];
const EMPTY_EDGES: LumenEdge[] = [];

function extractRawTimelineSpec(node: LumenNode | undefined): Record<string, unknown> | null {
  if (!node || node.type !== 'mediaNode') return null;
  if (node.data.timelineSpec && typeof node.data.timelineSpec === 'object') {
    return node.data.timelineSpec;
  }
  const paramSpec = node.data.params?.timeline_spec;
  if (paramSpec && typeof paramSpec === 'object') {
    return paramSpec as Record<string, unknown>;
  }
  return null;
}

export function TimelineStudioModal() {
  const storyboardOpen = useRuntimeStore((s) => s.storyboardOpen);
  const initialNodeIds = useRuntimeStore((s) => s.storyboardInitialNodeIds);
  const storyboardTimelineNodeId = useRuntimeStore((s) => s.storyboardTimelineNodeId);
  const closeStoryboardPlayer = useRuntimeStore((s) => s.closeStoryboardPlayer);
  const setStoryboardTimelineNodeId = useRuntimeStore((s) => s.setStoryboardTimelineNodeId);
  const showToast = useRuntimeStore((s) => s.showToast);
  const upsertJob = useRuntimeStore((s) => s.upsertTimelineRenderJob);
  const pulseHighlightNode = useRuntimeStore((s) => s.pulseHighlightNode);
  const requestViewportFocus = useRuntimeStore((s) => s.requestViewportFocus);

  const token = useAuthStore((s) => s.token);
  const user = useAuthStore((s) => s.user);
  const isAuthenticated = Boolean(token && user);

  const activeCanvasId = useCanvasStore((s) => s.activeCanvasId);
  const canEditActiveCanvas = useCanvasStore((s) => s.canEditActiveCanvas);
  const canvasTitle = useCanvasStore(
    (s) => s.canvases.find((c) => c.id === s.activeCanvasId)?.title || '分镜',
  );
  const nodes = useCanvasStore((s) => (storyboardOpen ? s.nodes : EMPTY_NODES));
  const edges = useCanvasStore((s) => (storyboardOpen ? s.edges : EMPTY_EDGES));
  const upsertServerNodesAndEdges = useCanvasStore((s) => s.upsertServerNodesAndEdges);

  const canEdit = Boolean(canEditActiveCanvas && isAuthenticated && activeCanvasId);
  const presence = usePresence(storyboardOpen, 200);

  const [timelineTitle, setTimelineTitle] = useState('成片工程');
  const [trackedNodeId, setTrackedNodeId] = useState<string | null>(null);
  const [loop, setLoop] = useState(false);
  const [inspectorTab, setInspectorTab] = useState<InspectorTab>('export');
  const [saveMode, setSaveMode] = useState<TimelineSaveMode>('new_node');
  const [finalJobId, setFinalJobId] = useState<string | null>(null);
  const [renderStarting, setRenderStarting] = useState(false);
  const [assistingAgent, setAssistingAgent] = useState(false);
  const [intake, setIntake] = useState<Intake | null>(null);
  const [confirmCloseOpen, setConfirmCloseOpen] = useState(false);
  const [closingSaveBusy, setClosingSaveBusy] = useState(false);
  const [tracksHeight, setTracksHeight] = useState(288);
  const [isNarrowScreen, setIsNarrowScreen] = useState(false);
  const [narrowDismissed, setNarrowDismissed] = useState(false);
  const [measuredDurations, setMeasuredDurations] = useState<Record<string, number>>({});

  const videoARef = useRef<HTMLVideoElement | null>(null);
  const videoBRef = useRef<HTMLVideoElement | null>(null);
  const imageARef = useRef<HTMLImageElement | null>(null);
  const imageBRef = useRef<HTMLImageElement | null>(null);
  const flashOverlayRef = useRef<HTMLDivElement | null>(null);
  const backdropPointerDownRef = useRef(false);
  const latestNodeIdRef = useRef<string | null>(null);
  const measuredDurationsRef = useRef<Record<string, number>>({});
  measuredDurationsRef.current = measuredDurations;
  const probedUrlsRef = useRef(new Set<string>());
  const unmountedRef = useRef(false);
  const wasOpenRef = useRef(false);
  const modalSessionEpochRef = useRef(0);
  const handledDoneJobIdRef = useRef<string | null>(null);
  const resizeCleanupRef = useRef<(() => void) | null>(null);
  const submittedRenderRef = useRef<{
    jobId: string;
    canvasId: string;
    sessionEpoch: number;
    nodeId: string | null;
    submittedRevision: number;
    submittedSeq: number;
    submittedSpec: TimelineSpec;
  } | null>(null);

  useEffect(() => {
    unmountedRef.current = false;
    return () => {
      unmountedRef.current = true;
      resizeCleanupRef.current?.();
      resizeCleanupRef.current = null;
    };
  }, []);

  const renderJob = useRuntimeStore((s) =>
    finalJobId ? s.timelineRenderJobs[finalJobId] : undefined,
  );
  const renderBusy =
    renderStarting || Boolean(renderJob && !isTerminalTimelineJobStatus(renderJob.status));

  const serverSpecRaw = useMemo(() => {
    if (!trackedNodeId) return null;
    const found = nodes.find((n) => n.id === trackedNodeId);
    return extractRawTimelineSpec(found);
  }, [nodes, trackedNodeId]);

  const handleNodeCreated = useCallback(
    (createdId: string) => {
      latestNodeIdRef.current = createdId;
      setTrackedNodeId(createdId);
      setStoryboardTimelineNodeId(createdId);
      setSaveMode((prev) => (prev === 'new_node' ? 'update_node' : prev));
    },
    [setStoryboardTimelineNodeId],
  );

  const activeSubmittedRender =
    submittedRenderRef.current &&
    finalJobId &&
    submittedRenderRef.current.jobId === finalJobId &&
    submittedRenderRef.current.canvasId === activeCanvasId &&
    submittedRenderRef.current.nodeId &&
    submittedRenderRef.current.nodeId === trackedNodeId
      ? submittedRenderRef.current
      : null;

  const state = useTimelineState({
    canvasId: activeCanvasId,
    canEdit,
    draftTitle: timelineTitle,
    onTitleSynced: setTimelineTitle,
    serverTitle: trackedNodeId ? nodes.find((n) => n.id === trackedNodeId)?.data.title : undefined,
    suppressAutoCreateDraft: saveMode === 'export_only' || renderBusy,
    serverSpecRaw,
    expectedRenderRevision: activeSubmittedRender
      ? activeSubmittedRender.submittedRevision + 1
      : null,
    expectedRenderSpec: activeSubmittedRender?.submittedSpec ?? null,
    onNodeCreated: handleNodeCreated,
  });

  useEffect(() => {
    latestNodeIdRef.current = state.nodeId;
    if (state.nodeId !== trackedNodeId) {
      setTrackedNodeId(state.nodeId);
    }
  }, [state.nodeId, trackedNodeId]);

  // Responsive viewport width check (< 960px friendly notice)
  useEffect(() => {
    if (!storyboardOpen || typeof window === 'undefined') return;
    const check = () => setIsNarrowScreen(window.innerWidth < 960);
    check();
    window.addEventListener('resize', check);
    return () => window.removeEventListener('resize', check);
  }, [storyboardOpen]);

  /* -------------------------- Canvas Media Catalog -------------------------- */

  const selfNodeId = state.nodeId ?? trackedNodeId;

  const { videoNodes, audioNodes, textNodes, mediaById } = useMemo(() => {
    const rawVideos: LumenMediaNode[] = [];
    const rawAudios: LumenMediaNode[] = [];
    const rawTexts: LumenMediaNode[] = [];
    const map = new Map<string, TimelineMediaInfo>();

    for (const n of nodes) {
      if (n.type !== 'mediaNode' || n.hidden) continue;
      if (n.id !== selfNodeId) {
        map.set(n.id, buildMediaInfo(n, measuredDurations));
      }
      if (isPlayableCanvasVideoNode(n) && n.id !== selfNodeId) rawVideos.push(n);
      else if (isPlayableCanvasAudioNode(n)) rawAudios.push(n);
      else if (isCanvasTextNodeWithContent(n)) rawTexts.push(n);
    }
    return {
      videoNodes: orderVideoNodesTopologically(rawVideos, edges),
      audioNodes: sortNodesByPosition(rawAudios),
      textNodes: sortNodesByPosition(rawTexts),
      mediaById: map,
    };
  }, [nodes, edges, measuredDurations, selfNodeId]);

  const resolveMedia = useCallback(
    (nodeId: string): TimelineMediaInfo | null => mediaById.get(nodeId) ?? null,
    [mediaById],
  );

  // Lazily probe metadata duration for nodes lacking `output.duration` (prioritizing spec-referenced nodes)
  useEffect(() => {
    if (!storyboardOpen) return;
    const specNodeIds = new Set<string>();
    for (const c of state.spec.video_clips) if (c.node_id) specNodeIds.add(c.node_id);
    for (const c of state.spec.voice_clips) if (c.node_id) specNodeIds.add(c.node_id);
    for (const c of state.spec.sfx_clips) {
      if (c.source_type === 'canvas_node' && c.node_id) specNodeIds.add(c.node_id);
    }
    if (state.spec.bgm?.source_type === 'canvas_node' && state.spec.bgm.node_id) {
      specNodeIds.add(state.spec.bgm.node_id);
    }

    const candidates = [...videoNodes, ...audioNodes];
    const prioritized = [
      ...candidates.filter((n) => specNodeIds.has(n.id)),
      ...candidates.filter((n) => !specNodeIds.has(n.id)),
    ];
    const toProbe: { id: string; url: string; kind: 'video' | 'audio' }[] = [];
    let extraCount = 0;
    for (const n of prioritized) {
      if (n.data.modality === 'image') continue;
      const isReferenced = specNodeIds.has(n.id);
      if (!isReferenced && extraCount >= 20) continue;
      const url = n.data.output?.url || '';
      if (!url || Number(n.data.output?.duration) > 0 || measuredDurationsRef.current[n.id]) continue;
      const key = `${n.id}|${url}`;
      if (probedUrlsRef.current.has(key)) continue;
      probedUrlsRef.current.add(key);
      if (!isReferenced) extraCount += 1;
      toProbe.push({
        id: n.id,
        url,
        kind: n.data.modality === 'video' ? 'video' : 'audio',
      });
    }
    for (const item of toProbe) {
      void probeMediaDurationSec(item.url, item.kind).then((dur) => {
        if (unmountedRef.current || !dur) return;
        setMeasuredDurations((prev) =>
          prev[item.id] && Math.abs(prev[item.id] - dur) < 0.05 ? prev : { ...prev, [item.id]: dur },
        );
      });
    }
  }, [storyboardOpen, videoNodes, audioNodes, state.spec]);

  // Backfill `source_duration_sec` once probed durations resolve for clips whose duration was initially unknown
  useEffect(() => {
    if (!storyboardOpen || !state.loaded) return;
    if (Object.keys(measuredDurations).length === 0) return;
    const expandUntouched = !state.dirty && !state.nodeId;
    state.backfillDurations((cur) => {
      let changed = false;
      const nextVideos = cur.video_clips.map((c) => {
        if (c.media_type === 'image' || c.source_duration_sec !== null || !c.node_id) return c;
        const realDur = measuredDurations[c.node_id];
        if (!Number.isFinite(realDur)) return c;
        const roundedDur = round3(realDur);
        if (roundedDur < 0.05) return c;
        let nextIn = c.in_sec;
        let nextOut = c.out_sec;
        let nextHold = c.hold_sec;
        if (expandUntouched && Math.abs(c.in_sec) < 0.001 && Math.abs(c.out_sec - 5) < 0.05) {
          nextOut = roundedDur;
          if (nextHold > 0 && roundedDur > 5) {
            nextHold = round3(Math.max(0, nextHold - (roundedDur - 5)));
          }
        } else if (nextOut > roundedDur) {
          nextOut = roundedDur;
          if (nextIn > nextOut - 0.1) nextIn = Math.max(0, round3(nextOut - 0.1));
        }
        changed = true;
        return {
          ...c,
          source_duration_sec: roundedDur,
          in_sec: nextIn,
          out_sec: Math.max(round3(nextIn + 0.1), nextOut),
          hold_sec: nextHold,
        };
      });

      const patchAudio = <
        T extends {
          node_id: string | null;
          source_duration_sec: number | null;
          in_sec: number;
          out_sec: number;
        },
      >(
        c: T,
        fallbackDur: number,
      ): T => {
        if (c.source_duration_sec !== null || !c.node_id) return c;
        const realDur = measuredDurations[c.node_id];
        if (!Number.isFinite(realDur)) return c;
        const roundedDur = round3(realDur);
        if (roundedDur < 0.05) return c;
        let nextIn = c.in_sec;
        let nextOut = c.out_sec;
        if (
          expandUntouched &&
          Math.abs(c.in_sec) < 0.001 &&
          Math.abs(c.out_sec - fallbackDur) < 0.05
        ) {
          nextOut = roundedDur;
        } else if (nextOut > roundedDur) {
          nextOut = roundedDur;
          if (nextIn > nextOut - 0.1) nextIn = Math.max(0, round3(nextOut - 0.1));
        }
        changed = true;
        return {
          ...c,
          source_duration_sec: roundedDur,
          in_sec: nextIn,
          out_sec: Math.max(round3(nextIn + 0.1), nextOut),
        };
      };

      const nextVoices = cur.voice_clips.map((c) => patchAudio(c, 3));
      const nextSfx = cur.sfx_clips.map((c) =>
        c.source_type === 'canvas_node' ? patchAudio(c, 1.5) : c,
      );
      let nextBgm = cur.bgm;
      if (
        nextBgm &&
        nextBgm.source_type === 'canvas_node' &&
        nextBgm.node_id &&
        (nextBgm.source_duration_sec == null || nextBgm.source_duration_sec <= 0)
      ) {
        const realDur = measuredDurations[nextBgm.node_id];
        const roundedDur = Number.isFinite(realDur) ? round3(realDur) : 0;
        if (roundedDur >= 0.05) {
          changed = true;
          nextBgm = { ...nextBgm, source_duration_sec: roundedDur };
        }
      }
      if (!changed) return cur;
      return {
        ...cur,
        video_clips: nextVideos,
        voice_clips: nextVoices,
        sfx_clips: nextSfx,
        bgm: nextBgm,
      };
    });
  }, [
    storyboardOpen,
    state.loaded,
    state.dirty,
    state.nodeId,
    state.backfillDurations,
    state.spec,
    measuredDurations,
  ]);

  /* -------------------------- Playback, Anchors & Context -------------------------- */

  const playback = useTimelinePlayback({
    enabled: storyboardOpen && state.loaded && !(isNarrowScreen && !narrowDismissed),
    spec: state.spec,
    layout: state.layout,
    resolveMedia,
    trackMix: state.trackMix,
    videoARef,
    videoBRef,
    imageARef,
    imageBRef,
    flashOverlayRef,
    loop,
  });

  state.playbackRef.current = playback;

  const anchorRefs = useMemo(() => {
    const seen = new Set<string>();
    const list: { nodeId: string; url: string }[] = [];
    const push = (nodeId: string | null | undefined) => {
      if (!nodeId || seen.has(nodeId)) return;
      const info = resolveMedia(nodeId);
      if (!info || !info.url || info.modality === 'image') return;
      seen.add(nodeId);
      list.push({ nodeId, url: info.url });
    };
    state.spec.video_clips.forEach((c) => {
      if (c.media_type === 'image') return;
      push(c.node_id);
    });
    state.spec.voice_clips.forEach((c) => push(c.node_id));
    state.spec.sfx_clips.forEach((c) => {
      if (c.source_type === 'canvas_node') push(c.node_id);
    });
    if (state.spec.bgm?.source_type === 'canvas_node') push(state.spec.bgm.node_id);
    return list;
  }, [state.spec, resolveMedia]);

  const anchorsByNode = useMediaAnchorsMap(
    activeCanvasId,
    anchorRefs,
    storyboardOpen && isAuthenticated,
  );

  const markers = useMemo(
    () => mapAnchorsToTimeline(state.spec, state.layout, anchorsByNode),
    [state.spec, state.layout, anchorsByNode],
  );

  const mediaStatus = useMemo(
    () => computeMediaRefStatus(state.spec, resolveMedia),
    [state.spec, resolveMedia],
  );

  const previewRatio = useMemo(() => {
    if (state.spec.canvas_ratio && state.spec.canvas_ratio !== 'auto') {
      return state.spec.canvas_ratio;
    }
    for (const c of state.spec.video_clips) {
      const r = resolveMedia(c.node_id)?.ratio;
      if (r && r !== 'auto' && r !== 'adaptive') return r;
    }
    return '16:9';
  }, [state.spec.canvas_ratio, state.spec.video_clips, resolveMedia]);

  const runAction = useCallback(
    (fn: (spec: TimelineSpec) => ActionResult, opts?: { coalesceKey?: string }): boolean => {
      let res: ActionResult;
      try {
        res = fn(state.spec);
      } catch (err) {
        if (!(err instanceof SubtitleImportError)) throw err;
        showToast(err.message, 'warning');
        return false;
      }
      if ('error' in res) {
        showToast(res.error, 'warning');
        return false;
      }
      if (res.confirmation && !window.confirm(res.confirmation + '\n确定按上述方式导入并替换当前字幕轨吗？')) return false;
      state.commit(() => res.spec, { ...opts, select: res.select, pauseAt: res.pauseAt });
      if (res.message) {
        showToast(res.message, 'info');
      }
      return true;
    },
    [showToast, state],
  );

  // Switch inspector tab automatically when user selects a clip on the tracks
  useEffect(() => {
    if (state.selection) {
      setInspectorTab('clip');
    }
  }, [state.selection]);

  // Keep saveMode valid when permissions change
  useEffect(() => {
    if (!canEdit) {
      setSaveMode('export_only');
    } else if (saveMode === 'update_node' && !state.nodeId) {
      setSaveMode('new_node');
    }
  }, [canEdit, saveMode, state.nodeId]);

  /* -------------------------- Open / Close Initialization -------------------------- */

  useEffect(() => {
    if (!storyboardOpen) {
      if (wasOpenRef.current) {
        wasOpenRef.current = false;
        modalSessionEpochRef.current += 1;
        resizeCleanupRef.current?.();
        resizeCleanupRef.current = null;
        playback.pause();
        setIntake(null);
        state.unload();
        setTrackedNodeId(null);
        latestNodeIdRef.current = null;
        setConfirmCloseOpen(false);
        setNarrowDismissed(false);
      }
      return;
    }
    if (wasOpenRef.current) return;
    wasOpenRef.current = true;
    const openSessionEpoch = ++modalSessionEpochRef.current;

    useAudioPlaybackStore.getState().stop();
    setConfirmCloseOpen(false);
    setNarrowDismissed(false);

    const cs = useCanvasStore.getState();
    const curTitle = cs.canvases.find((c) => c.id === cs.activeCanvasId)?.title || '分镜';
    const canEditNow = Boolean(cs.canEditActiveCanvas && isAuthenticated && cs.activeCanvasId);

    let targetNode: LumenMediaNode | null = null;
    if (storyboardTimelineNodeId) {
      const found = cs.nodes.find((n) => n.id === storyboardTimelineNodeId);
      if (found && found.type === 'mediaNode') targetNode = found;
    } else if (initialNodeIds.length === 1) {
      const found = cs.nodes.find((n) => n.id === initialNodeIds[0]);
      if (found && found.type === 'mediaNode' && extractRawTimelineSpec(found)) {
        targetNode = found;
      }
    } else if (initialNodeIds.length === 0) {
      const existingTimelines = cs.nodes.filter(
        (n): n is LumenMediaNode =>
          n.type === 'mediaNode' && !n.hidden && Boolean(extractRawTimelineSpec(n)),
      );
      if (existingTimelines.length > 0) {
        targetNode = [...existingTimelines].sort((a, b) => {
          const revA = Number(extractRawTimelineSpec(a)?.revision ?? 0) || 0;
          const revB = Number(extractRawTimelineSpec(b)?.revision ?? 0) || 0;
          if (revB !== revA) return revB - revA;
          return String(b.data.created_at ?? '').localeCompare(String(a.data.created_at ?? ''));
        })[0];
      }
    }

    if (targetNode) {
      const rawSpec = extractRawTimelineSpec(targetNode);
      const coerced = coerceTimelineSpec(rawSpec);
      const initialTitle = targetNode.data.title || `${curTitle} · 成片工程`;
      latestNodeIdRef.current = targetNode.id;
      setTrackedNodeId(targetNode.id);
      setTimelineTitle(initialTitle);
      setSaveMode(canEditNow ? 'update_node' : 'export_only');
      setInspectorTab('export');
      if (coerced) {
        state.load(coerced, { nodeId: targetNode.id, markClean: true, title: initialTitle });
      } else if (cs.activeCanvasId && isAuthenticated) {
        const nid = targetNode.id;
        const cid = cs.activeCanvasId;
        void fetchTimelineSnapshotApi(cid, nid)
          .then((snap) => {
            if (
              !useRuntimeStore.getState().storyboardOpen ||
              modalSessionEpochRef.current !== openSessionEpoch ||
              useCanvasStore.getState().activeCanvasId !== cid
            ) {
              return;
            }
            const loadedSpec = coerceTimelineSpec(snap.timeline_spec);
            if (loadedSpec) {
              state.load(loadedSpec, { nodeId: nid, markClean: true, title: initialTitle });
            }
          })
          .catch((err) => {
            if (
              !useRuntimeStore.getState().storyboardOpen ||
              modalSessionEpochRef.current !== openSessionEpoch
            ) {
              return;
            }
            showToast(err instanceof Error ? err.message : '读取时间轴失败', 'warning');
          });
      }
    } else {
      // Smart initial timeline from canvas graph (exclude existing timeline composition nodes when unselected)
      const hasRawShots = cs.nodes.some(
        (n) =>
          (isPlayableCanvasVideoNode(n) || isPlayableCanvasImageNode(n)) &&
          !extractRawTimelineSpec(n),
      );
      const candidateNodes =
        initialNodeIds.length === 0 && hasRawShots
          ? cs.nodes.filter((n) => !extractRawTimelineSpec(n))
          : cs.nodes;
      const plan = planInitialTimeline(candidateNodes, cs.edges, initialNodeIds);
      const apply = (plan: Intake['plan']) => {
        setIntake(null);
        let built: TimelineSpec;
        try {
          built = buildInitialTimelineSpec(plan, measuredDurationsRef.current, {
            onSubtitleWarning(message) {
              if (!window.confirm(message + '\n确定按上述方式导入字幕吗？')) {
                throw new SubtitleImportError('已跳过字幕导入，原文本节点已保留');
              }
            },
          });
        } catch (err) {
          if (!(err instanceof SubtitleImportError)) throw err;
          showToast(err.message, 'warning');
          built = buildInitialTimelineSpec({ ...plan, subtitleNode: null }, measuredDurationsRef.current);
        }
        const initialTitle = `${curTitle} · 成片工程`;
        latestNodeIdRef.current = null;
        setTrackedNodeId(null);
        setTimelineTitle(initialTitle);
        setSaveMode(canEditNow ? 'new_node' : 'export_only');
        setInspectorTab('export');
        state.load(built, { nodeId: null, markClean: true, title: initialTitle });
        if (plan.videos.length) {
          const picked = plan.videos.some(n => initialNodeIds.includes(n.id));
          const names = plan.videos.slice(0, 3).map(n => n.data.title).join('、');
          showToast(`已按${picked ? '选区' : '画布'}加入 ${plan.videos.length} 段 · ${names}${plan.videos.length > 3 ? '…' : ''}`, 'info');
        }
      };
      const parents = originalClips(plan, cs.edges);
      if (parents.size) setIntake({ plan, parents, apply });
      else apply(plan);
    }

    // Reattach any active final render job belonging to the current user and this session/node
    const currentUserId = useAuthStore.getState().user?.id;
    const submitted = submittedRenderRef.current;
    const jobs = Object.values(useRuntimeStore.getState().timelineRenderJobs);
    const liveFinal = jobs.find(
      (j) =>
        j.canvas_id === cs.activeCanvasId &&
        (!j.user_id || !currentUserId || j.user_id === currentUserId) &&
        j.kind === 'render' &&
        j.quality !== 'proxy' &&
        !isTerminalTimelineJobStatus(j.status) &&
        (targetNode
          ? j.client_timeline_node_id === targetNode.id ||
            (submitted?.jobId === j.job_id && submitted.nodeId === targetNode.id)
          : submitted?.jobId === j.job_id && !j.client_timeline_node_id),
    );
    setFinalJobId(liveFinal?.job_id ?? null);
  }, [
    storyboardOpen,
    storyboardTimelineNodeId,
    initialNodeIds,
    isAuthenticated,
    playback,
    showToast,
    state,
  ]);

  /* -------------------------- Final MP4 Render Controller -------------------------- */

  useTimelineJobPolling(activeCanvasId, finalJobId, renderJob?.status, 'render');

  // Sync canvas store and session node/revision when final render job finishes
  useEffect(() => {
    if (!renderJob || renderJob.status !== 'done' || !activeCanvasId) return;
    if (renderJob.canvas_id && renderJob.canvas_id !== activeCanvasId) return;
    const isOwnJob = !renderJob.user_id || !user?.id || renderJob.user_id === user.id;
    if (!isOwnJob) return;
    if (handledDoneJobIdRef.current === renderJob.job_id) return;
    handledDoneJobIdRef.current = renderJob.job_id;
    const resultNodeId = renderJob.result?.node_id;
    if (!resultNodeId) return;

    const submitted =
      submittedRenderRef.current?.jobId === renderJob.job_id ? submittedRenderRef.current : null;
    const isSameSubmittedSession =
      storyboardOpen &&
      submitted !== null &&
      submitted.canvasId === activeCanvasId &&
      submitted.sessionEpoch === state.getSessionEpoch();
    const shouldAdoptNode =
      !state.nodeId ||
      renderJob.save_mode === 'new_node' ||
      Boolean(renderJob.result?.target_deleted_fallback);

    if (shouldAdoptNode) {
      if (isSameSubmittedSession) {
        const adoptedRev =
          typeof renderJob.result?.revision === 'number' ? renderJob.result.revision : 1;
        const untouchedSinceSubmit =
          !state.dirty || state.getSeq() === submitted.submittedSeq;
        state.adoptRenderedNode(resultNodeId, adoptedRev, {
          markClean: untouchedSinceSubmit,
          title: timelineTitle,
        });
        handleNodeCreated(resultNodeId);
      }
    } else if (
      storyboardOpen &&
      isOwnJob &&
      (isSameSubmittedSession ||
        (Boolean(state.nodeId) &&
          resultNodeId === state.nodeId &&
          renderJob.save_mode === 'update_node')) &&
      renderJob.result?.spec_overwritten === true &&
      renderJob.result?.base_revision === state.getBaseRevision() &&
      typeof renderJob.result?.revision === 'number'
    ) {
      state.advanceRevisionFromRender(
        resultNodeId,
        renderJob.result.base_revision,
        renderJob.result.revision,
      );
    }

    const originCanvasId = activeCanvasId;
    const before = useCanvasStore.getState().nodes.find((n) => n.id === resultNodeId);
    const epoch = getCanvasEpoch();
    const generation = getCanvasSessionGeneration();
    void fetchCanvasDetail(originCanvasId)
      .then((detail) => {
        if (generation !== getCanvasSessionGeneration() || epoch !== getCanvasEpoch() ||
            useCanvasStore.getState().activeCanvasId !== originCanvasId || detail.id !== originCanvasId) return;
        const live = useCanvasStore.getState();
        const node = live.nodes.find((n) => n.id === resultNodeId);
        // A newer edit, deletion or SSE update takes precedence over the snapshot.
        if (node !== before || live.hasPendingNodeMutation(resultNodeId)) return;
        const existing = new Set(live.edges.map((edge) => edge.id));
        const incoming = (detail.nodes ?? []).filter((n) => n.id === resultNodeId);
        if (!incoming.length) return;
        upsertServerNodesAndEdges(
          incoming as unknown as Record<string, unknown>[],
          (detail.edges ?? []).filter((edge) => !existing.has(edge.id) &&
            (edge.target_node_id === resultNodeId || edge.source_node_id === resultNodeId)
          ) as unknown as Record<string, unknown>[],
        );
      })
      .catch(() => {});
  }, [
    renderJob,
    activeCanvasId,
    storyboardOpen,
    user?.id,
    state,
    timelineTitle,
    handleNodeCreated,
    upsertServerNodesAndEdges,
  ]);

  const handleStartFinalRender = useCallback(async () => {
    setInspectorTab('export');
    if (!activeCanvasId || !isAuthenticated || renderBusy) return;
    const issues = validateSpecForRender(state.spec, state.layout);
    if (issues.length > 0) {
      showToast(issues[0], 'warning');
      return;
    }
    if (Object.values(mediaStatus).includes('offline')) {
      showToast('时间轴中存在离线素材，请先在右侧导出面板一键移除离线片段', 'warning');
      return;
    }

    const effMode: TimelineSaveMode = !canEdit
      ? 'export_only'
      : saveMode === 'update_node' && !state.nodeId
        ? 'new_node'
        : saveMode;

    setRenderStarting(true);
    try {
      if (
        effMode === 'update_node' &&
        state.nodeId &&
        (state.dirty || state.saveState === 'saving')
      ) {
        const ok = await state.saveNow();
        if (!ok) {
          showToast('保存时间轴草稿失败，请先解决冲突或重试后再导出成片', 'warning');
          return;
        }
      }
      const postSaveNodeId = state.getNodeId();
      const postSaveRev = state.getBaseRevision();
      const postSaveSpec = state.getLatestSpec();
      const over = audioOverruns(postSaveSpec, computeTimelineLayout(postSaveSpec).total_duration_sec);
      if (over.length && !window.confirm(
        over.map(item => item.message).join('\n') + '\n按当前片长继续导出吗？取消后可在导出面板延长末镜。',
      )) return;
      const postSaveSeq = state.getSeq();
      const sessionEpoch = state.getSessionEpoch();
      const targetId =
        effMode === 'update_node' && postSaveNodeId ? postSaveNodeId : undefined;

      const res = await startTimelineRenderApi(activeCanvasId, {
        timeline_spec: { ...normalizeSpecClient(postSaveSpec), revision: postSaveRev },
        ...(targetId ? { target_node_id: targetId, expected_revision: postSaveRev } : {}),
        save_mode: effMode,
        quality: 'final',
        title: targetId ? undefined : timelineTitle.trim() || `${canvasTitle || '分镜'} · 成片工程`,
      });
      submittedRenderRef.current = {
        jobId: res.job_id,
        canvasId: activeCanvasId,
        sessionEpoch,
        nodeId: targetId ?? null,
        submittedRevision: postSaveRev,
        submittedSeq: postSaveSeq,
        submittedSpec: postSaveSpec,
      };
      const initialJob: TimelineRenderJob = {
        job_id: res.job_id,
        canvas_id: activeCanvasId,
        kind: 'render',
        quality: 'final',
        save_mode: effMode,
        status: res.status || 'queued',
        progress: 0,
        stage: '排队合成中…',
        result: null,
        error: null,
        client_timeline_node_id: postSaveNodeId,
      };
      upsertJob(initialJob);
      setFinalJobId(res.job_id);
    } catch (err) {
      if (isTimelineConflictError(err)) {
        showToast(
          `版本冲突：云端已更新${err.currentRevision != null ? `至 r${err.currentRevision}` : ''}，请先同步或覆盖保存`,
          'warning',
        );
      } else {
        showToast(err instanceof Error ? err.message : '提交成片渲染失败', 'warning');
      }
    } finally {
      setRenderStarting(false);
    }
  }, [
    activeCanvasId,
    isAuthenticated,
    renderBusy,
    state,
    mediaStatus,
    canEdit,
    saveMode,
    timelineTitle,
    canvasTitle,
    upsertJob,
    showToast,
  ]);

  const handleCancelFinalRender = useCallback(async () => {
    if (!activeCanvasId || !finalJobId) return;
    try {
      await cancelTimelineRenderJobApi(activeCanvasId, finalJobId);
      upsertJob({
        ...(renderJob ?? {
          job_id: finalJobId,
          canvas_id: activeCanvasId,
          kind: 'render',
          quality: 'final',
          progress: 0,
          result: null,
          error: null,
        }),
        status: 'cancelled',
        stage: '已取消',
      });
      showToast('已发送取消渲染指令', 'info');
    } catch (err) {
      showToast(err instanceof Error ? err.message : '取消渲染失败', 'warning');
    }
  }, [activeCanvasId, finalJobId, renderJob, showToast, upsertJob]);

  /* -------------------------- AI Assist & Close Guards -------------------------- */

  const handoffInFlight = useRef(false);
  const handoffToAgent = useCallback(async (sound?: { description: string; durationSec: number }) => {
    if (!canEdit || handoffInFlight.current) return;
    const hasShots = state.spec.video_clips.length > 0;
    if (!hasShots && !sound) {
      showToast('请先添加至少 1 个镜头，再交给 AI 协助精剪', 'warning');
      return;
    }
    playback.pause();
    const epoch = state.getSessionEpoch();
    const edit = state.getEditKey();
    const time = playback.getTime();
    const originThread = useRuntimeStore.getState().activeComposerThreadId;
    if (hasShots && (state.dirty || !state.nodeId || state.saveState === 'saving' || state.saveState === 'conflict')) {
      handoffInFlight.current = true;
      setAssistingAgent(true);
      try {
        const saved = await state.saveNow();
        if (epoch !== state.getSessionEpoch() || !useRuntimeStore.getState().storyboardOpen) return;
        if (!saved) {
          showToast('保存时间轴草稿失败，请先解决冲突或重试', 'warning');
          return;
        }
        if (edit !== state.getEditKey()) {
          showToast('保存期间有新修改，已保留在剪辑台。请核对后再交给 Agent', 'info');
          return;
        }
      } finally {
        handoffInFlight.current = false;
        setAssistingAgent(false);
      }
    }
    const targetNodeId = state.getNodeId() || latestNodeIdRef.current;
    const cs = useCanvasStore.getState();
    const rt = useRuntimeStore.getState();
    const targetNode = targetNodeId ? cs.nodes.find(n => n.id === targetNodeId) : undefined;
    if (!cs.canEditActiveCanvas || cs.activeCanvasId !== activeCanvasId ||
        (originThread && rt.activeComposerThreadId !== originThread) ||
        ((targetNodeId || hasShots) && !targetNode)) {
      showToast('画布、成片或会话已变动，请核对后再试', 'warning');
      return;
    }
    const otherRefs = rt.composerRefNodeIds.some(id => id !== targetNodeId);
    if (sound) {
      if ((otherRefs || rt.composerDraft.trim() || rt.timelineTarget) &&
          !window.confirm('拟音需求将替换输入框里的文字和节点引用，继续吗？')) return;
      const name = targetNode?.data.title?.trim();
      const tail = name ? `（生成后我将拖入 @${name} 的 ${round2(time)}s 处）` : '';
      rt.clearComposerRefNodes();
      if (targetNodeId) {
        rt.addComposerRefNodes([targetNodeId]);
        if (name) rt.addComposerMentionLinkedNode(targetNodeId);
      }
      rt.setComposerDraft(`请在画布上生成一段约 ${sound.durationSec} 秒的纯音效节点：${sound.description}${tail}`);
      rt.setComposerBanner({ kind: 'delivered', agentText: '已将拟音需求填入对话框，核对后可发送给 Agent' });
    } else if (targetNodeId) {
      if (otherRefs && !window.confirm('精剪将替换输入框中的节点引用，保留原有文字。继续吗？')) return;
      const detail = [`播放头 ${formatTimecode(time)}`,
        describeShot(state.selection, state.spec, state.layout)].filter(Boolean).join(' · ');
      rt.setComposerRefNodes([targetNodeId]);
      rt.clearComposerMentionLinkedNodes();
      useRuntimeStore.setState({ timelineTarget: { nodeId: targetNodeId, detail } });
      rt.setComposerBanner(null);
    }
    for (const n of cs.nodes) if (n.selected) rt.excludeSelectedNodeId(n.id);
    cs.setReceptionOpen(true);
    rt.triggerComposerExpand();
    closeStoryboardPlayer();
  }, [activeCanvasId, canEdit, closeStoryboardPlayer, playback, showToast, state]);

  const requestClose = useCallback(() => {
    if (state.dirty && canEdit && state.spec.video_clips.length > 0) {
      setConfirmCloseOpen(true);
      return;
    }
    closeStoryboardPlayer();
  }, [canEdit, closeStoryboardPlayer, state.dirty, state.spec.video_clips.length]);

  useEscapeLayer(
    storyboardOpen,
    () => {
      if (intake) { closeStoryboardPlayer(); return true; }
      if (confirmCloseOpen) {
        setConfirmCloseOpen(false);
        return true;
      }
      requestClose();
      return true;
    },
    LAYERS.MODAL,
  );

  const handleLocateNodeOnCanvas = useCallback(
    (nodeId: string) => {
      playback.pause();
      closeStoryboardPlayer();
      window.setTimeout(() => {
        requestViewportFocus({ nodeIds: [nodeId], highlight: true, ts: Date.now() });
        pulseHighlightNode(nodeId);
      }, 60);
    },
    [closeStoryboardPlayer, playback, pulseHighlightNode, requestViewportFocus],
  );

  // Horizontal splitter drag between upper stage and lower tracks panel
  const handleStartResizeTracks = (startY: number) => {
    resizeCleanupRef.current?.();
    resizeCleanupRef.current = null;
    const origH = tracksHeight;
    const onMove = (ev: PointerEvent) => {
      const dy = startY - ev.clientY;
      setTracksHeight(clamp(origH + dy, 210, 440));
    };
    const detach = () => {
      window.removeEventListener('pointermove', onMove, true);
      window.removeEventListener('pointerup', onUp, true);
      window.removeEventListener('pointercancel', onUp, true);
    };
    const onUp = () => {
      detach();
      resizeCleanupRef.current = null;
    };
    resizeCleanupRef.current = detach;
    window.addEventListener('pointermove', onMove, true);
    window.addEventListener('pointerup', onUp, true);
    window.addEventListener('pointercancel', onUp, true);
  };

  const ctxValue = useMemo<TimelineStudioContextValue>(
    () => ({
      canvasId: activeCanvasId,
      canEdit,
      isAuthenticated,
      state,
      playback,
      resolveMedia,
      mediaStatus,
      markers,
      anchorsByNode,
      videoNodes,
      audioNodes,
      textNodes,
      timelineTitle,
      setTimelineTitle,
      runAction,
      notify: showToast,
      previewRatio,
      hotkeysBlocked: confirmCloseOpen || !!intake,
    }),
    [
      activeCanvasId,
      canEdit,
      isAuthenticated,
      state,
      playback,
      resolveMedia,
      mediaStatus,
      markers,
      anchorsByNode,
      videoNodes,
      audioNodes,
      textNodes,
      timelineTitle,
      runAction,
      showToast,
      previewRatio,
      intake,
      confirmCloseOpen,
    ],
  );

  if (!presence.mounted || typeof document === 'undefined') return null;

  /* -------------------------- Status Pill -------------------------- */

  const renderDraftStatusPill = () => {
    if (!canEdit) {
      return (
        <Tooltip label="只读模式：本地试剪不会改动原画布" toggleOnClick>
          <span
            tabIndex={0}
            className="inline-flex rounded-full focus-visible:ring-2 focus-visible:ring-accent-ring focus-visible:outline-none cursor-help"
          >
            <Badge tone="warn">只读预览</Badge>
          </span>
        </Tooltip>
      );
    }
    if (state.saveState === 'saving') {
      return (
        <span className="inline-flex h-7 items-center gap-1.5 rounded-full border border-line bg-control/65 px-2.5 text-[11px] text-fg-muted">
          <Loader2 className="h-3 w-3 animate-spin text-accent" />
          保存中...
        </span>
      );
    }
    if (state.saveState === 'conflict') {
      return <Badge tone="danger">版本冲突</Badge>;
    }
    if (state.saveState === 'error') {
      return (
        <button
          type="button"
          onClick={() => void state.saveNow()}
          title={state.saveError || '保存失败，点击重试'}
          className="inline-flex h-7 items-center gap-1 rounded-full border border-warn/40 bg-warn/12 px-2.5 text-[11px] font-medium text-warn hover:bg-warn/20 cursor-pointer"
        >
          <AlertTriangle className="h-3 w-3" />
          保存失败 · 重试
        </button>
      );
    }
    if (state.dirty) {
      return (
        <button
          type="button"
          onClick={() => void state.saveNow()}
          disabled={state.spec.video_clips.length === 0}
          title="停止操作 3 秒后会自动保存，也可点击立即保存草稿"
          className="inline-flex h-7 items-center gap-1.5 rounded-full border border-accent/35 bg-accent-soft px-3 text-[12px] font-medium text-accent hover:border-accent/60 disabled:opacity-40 cursor-pointer"
        >
          <CloudUpload className="h-3.5 w-3.5" />
          保存草稿
        </button>
      );
    }
    if (state.nodeId) {
      return (
        <span
          title="草稿已同步至当前成片节点（停止操作 3 秒自动保存）"
          className="inline-flex h-7 items-center gap-1 rounded-full border border-ok/30 bg-ok/10 px-2.5 text-[11px] font-medium text-ok tabular-nums"
        >
          <Check className="h-3 w-3" />
          已保存 r{state.baseRevision}
        </span>
      );
    }
    return (
      <button
        type="button"
        onClick={() => void state.saveNow()}
        disabled={state.spec.video_clips.length === 0}
        title="在画布上创建一个时间轴草稿节点，方便随时续剪或交给 Agent"
        className="inline-flex h-7 items-center gap-1.5 rounded-full border border-line bg-control/65 px-2.5 text-[11px] font-medium text-fg-muted hover:border-line-strong hover:text-fg disabled:opacity-40 cursor-pointer"
      >
        <CloudUpload className="h-3 w-3" />
        保存草稿
      </button>
    );
  };

  return createPortal(
    <div
      role="dialog"
      aria-modal="true"
      aria-label="分镜剪辑台 · Timeline Studio"
      style={{ zIndex: LAYERS.MODAL }}
      onPointerDown={(e) => {
        backdropPointerDownRef.current = e.target === e.currentTarget;
      }}
      onPointerUp={(e) => {
        if (e.target !== e.currentTarget) backdropPointerDownRef.current = false;
      }}
      onClick={(e) => {
        const hitBackdrop = e.target === e.currentTarget && backdropPointerDownRef.current;
        backdropPointerDownRef.current = false;
        if (hitBackdrop) requestClose();
      }}
      className={`fixed inset-0 flex items-center justify-center p-2 sm:p-3 transition-opacity duration-180 ${
        presence.active
          ? 'bg-scrim opacity-100 backdrop-blur-[6px]'
          : 'pointer-events-none opacity-0'
      }`}
    >
      {intake && <TimelineIntake intake={intake} cancel={closeStoryboardPlayer} />}
      <div
        hidden={!!intake}
        style={intake ? { display: 'none' } : undefined}
        onClick={(e) => e.stopPropagation()}
        className={`relative flex h-[min(936px,calc(100dvh-16px))] w-[min(1580px,calc(100vw-16px))] flex-col overflow-hidden rounded-[20px] border border-line-strong/85 bg-shell/98 text-fg shadow-lm-lg backdrop-blur-2xl transition-[opacity,transform] duration-200 ${
          presence.active ? 'scale-100 opacity-100' : 'scale-[0.985] opacity-0'
        }`}
      >
        {/* Top Studio Header Bar */}
        <header className="flex shrink-0 flex-wrap items-center justify-between gap-2 border-b border-line bg-panel/85 px-4 py-2.5">
          <div className="flex min-w-0 items-center gap-2.5">
            <div className="flex h-8 w-8 shrink-0 items-center justify-center rounded-[10px] border border-accent/30 bg-accent-soft text-accent">
              <Clapperboard className="h-4 w-4" />
            </div>
            <div className="min-w-0">
              <div className="flex items-center gap-2">
                <span className="truncate text-[14px] font-semibold text-fg">
                  分镜剪辑台
                </span>
                <span className="hidden truncate text-[12px] text-fg-muted md:inline">
                  · {timelineTitle || `${canvasTitle} · 成片工程`}
                </span>
                <Badge tone="neutral">
                  {state.spec.video_clips.length} 镜 · {formatSec(state.layout.total_duration_sec)}
                </Badge>
              </div>
            </div>
          </div>

          <div className="flex flex-wrap items-center gap-1.5">
            <div className="flex items-center gap-0.5 rounded-full border border-line bg-control/55 p-0.5">
              <IconButton
                size="xs"
                disabled={!state.canUndo}
                onClick={state.undo}
                title={shortcut('撤销 (Ctrl+Z)')}
                aria-label="撤销"
              >
                <Undo2 className="h-3.5 w-3.5" />
              </IconButton>
              <IconButton
                size="xs"
                disabled={!state.canRedo}
                onClick={state.redo}
                title={shortcut('重做 (Ctrl+Shift+Z)')}
                aria-label="重做"
              >
                <Redo2 className="h-3.5 w-3.5" />
              </IconButton>
            </div>

            {renderDraftStatusPill()}
            <details className="relative text-[11px] text-fg-muted">
              <summary className="cursor-pointer">入剪清单 · {state.spec.video_clips.length} 段</summary>
              <ol className="absolute top-full right-0 z-40 mt-2 max-h-64 w-60 overflow-auto rounded-lg border border-line bg-panel p-3 shadow-lm-lg">
                {state.spec.video_clips.map((v, i) => <li key={v.clip_id} className="truncate py-1">
                  {i + 1}. {v.title || '镜头'}{v.source_version ? ' · v' + v.source_version : ''}
                </li>)}
              </ol>
            </details>

            <span className="mx-0.5 h-4 w-px bg-line" />

            <Button
              size="sm"
              loading={assistingAgent}
              disabled={!canEdit || state.spec.video_clips.length === 0}
              onClick={() => void handoffToAgent()}
              icon={<Sparkles className="h-3.5 w-3.5 text-accent" />}
              title={
                canEdit
                  ? '保存草稿并将成片、播放头和选中片段带入对话。发送后即使只做分析也可能产生模型费用'
                  : '只读画布无法发起 AI 协助精剪'
              }
            >
              AI 协助精剪
            </Button>

            <Button
              variant="primary"
              size="sm"
              disabled={!isAuthenticated || !activeCanvasId || state.spec.video_clips.length === 0}
              onClick={() => {
                if (renderBusy) {
                  setInspectorTab('export');
                } else {
                  void handleStartFinalRender();
                }
              }}
              icon={
                renderBusy ? (
                  <Loader2 className="h-3.5 w-3.5 animate-spin" />
                ) : (
                  <Download className="h-3.5 w-3.5" />
                )
              }
            >
              {renderBusy
                ? `正在渲染 ${Math.round(renderJob?.progress ?? 0)}%`
                : '导出成片 MP4'}
            </Button>

            <IconButton size="sm" onClick={requestClose} title="关闭剪辑台 (Esc)" aria-label="关闭剪辑台">
              <X className="h-4 w-4" />
            </IconButton>
          </div>
        </header>

        {/* Remote Revision Sync Banner (when dirty & Agent / collaborator updated config.timeline_spec) */}
        {state.remoteUpdate && state.saveState !== 'conflict' && (
          <div className="flex shrink-0 flex-wrap items-center justify-between gap-2 border-b border-accent/30 bg-accent-soft/75 px-4 py-2 text-[12px] text-fg">
            <span className="inline-flex items-center gap-1.5 font-medium">
              <RefreshCw className="h-3.5 w-3.5 text-accent" />
              时间轴已被更新 (r{state.remoteUpdate.revision}){shortcut('（当前本地修改仍可通过 Ctrl+Z 找回）')}
            </span>
            <div className="flex items-center gap-1.5">
              <Button size="sm" variant="primary" onClick={state.syncRemote} className="!h-6 !text-[11px]">
                同步加载 r{state.remoteUpdate.revision}
              </Button>
              <Button
                size="sm"
                variant="secondary"
                onClick={() => void state.resolveConflict('overwrite')}
                className="!h-6 !text-[11px]"
              >
                保留本地并覆盖
              </Button>
            </div>
          </div>
        )}

        {/* 409 Optimistic Concurrency Conflict Banner */}
        {state.saveState === 'conflict' && (
          <div className="flex shrink-0 flex-wrap items-center justify-between gap-2 border-b border-danger/35 bg-danger/12 px-4 py-2 text-[12px] text-danger">
            <span className="inline-flex items-center gap-1.5 font-medium">
              <AlertTriangle className="h-3.5 w-3.5 shrink-0" />
              保存冲突：{state.saveError || '时间轴已被他人或 Agent 更新'}
              {state.conflictRevision != null ? `（云端版本 r${state.conflictRevision}）` : ''}
            </span>
            <div className="flex items-center gap-1.5">
              <Button
                size="sm"
                variant="secondary"
                onClick={() => void state.resolveConflict('reload')}
                className="!h-6 !text-[11px]"
              >
                同步加载云端版本
              </Button>
              <Button
                size="sm"
                variant="danger"
                onClick={() => void state.resolveConflict('overwrite')}
                className="!h-6 !text-[11px]"
              >
                以本地草稿覆盖保存
              </Button>
            </div>
          </div>
        )}

        {/* Main Studio Body */}
        {isNarrowScreen && !narrowDismissed ? (
          <div className="flex min-h-0 flex-1 flex-col items-center justify-center gap-3 p-6 text-center">
            <div className="flex h-11 w-11 items-center justify-center rounded-[14px] border border-line bg-panel text-accent shadow-lm-sm">
              <Monitor className="h-5 w-5" />
            </div>
            <div className="text-[15px] font-semibold text-fg">当前窗口宽度较窄（&lt; 960px）</div>
            <p className="max-w-md text-[12px] leading-relaxed text-fg-muted">
              多轨分镜剪辑台包含素材库、实时预览监看器、属性检查器与 5 条音视频时间轨道，建议将浏览器窗口拉宽至 960px 以上获得最佳精剪体验。
            </p>
            <div className="flex items-center gap-2 pt-1">
              <Button size="sm" variant="secondary" onClick={requestClose}>
                返回画布
              </Button>
              <Button size="sm" variant="primary" onClick={() => setNarrowDismissed(true)}>
                继续使用剪辑台
              </Button>
            </div>
          </div>
        ) : (
          <TimelineStudioContext.Provider value={ctxValue}>
            <div className="flex min-h-0 flex-1 flex-col p-2.5 gap-1.5">
              {/* Upper 3-Column Stage: MediaBin | PreviewStage | ClipInspector */}
              <div className="grid min-h-[240px] flex-1 grid-cols-[264px_minmax(0,1fr)_320px] gap-2.5">
                <MediaBinSidebar onRequestAiSfx={(description, durationSec) => void handoffToAgent({ description, durationSec })} />
                <PreviewStage
                  videoARef={videoARef}
                  videoBRef={videoBRef}
                  imageARef={imageARef}
                  imageBRef={imageBRef}
                  flashOverlayRef={flashOverlayRef}
                  loop={loop}
                  setLoop={setLoop}
                />
                <ClipInspectorPanel
                  tab={inspectorTab}
                  onTabChange={setInspectorTab}
                  saveMode={saveMode}
                  onSaveModeChange={setSaveMode}
                  renderJob={renderJob}
                  renderStarting={renderStarting}
                  onStartRender={() => void handleStartFinalRender()}
                  onCancelRender={() => void handleCancelFinalRender()}
                  onLocateNodeOnCanvas={handleLocateNodeOnCanvas}
                  canvasTitle={canvasTitle}
                />
              </div>

              {/* Draggable Horizontal Resize Handle */}
              <div
                title="上下拖动调整轨道区高度"
                onPointerDown={(e) => {
                  if (e.button !== 0) return;
                  e.preventDefault();
                  handleStartResizeTracks(e.clientY);
                }}
                className="group flex h-2 shrink-0 cursor-row-resize items-center justify-center"
              >
                <span className="h-1 w-12 rounded-full bg-line transition-colors group-hover:bg-accent/65" />
              </div>

              {/* Lower Multi-Track Timeline */}
              <div style={{ height: tracksHeight }} className="flex min-h-0 shrink-0 flex-col">
                <TimelineTracksPanel />
              </div>
            </div>
          </TimelineStudioContext.Provider>
        )}

        {/* Unsaved Changes Close Confirmation Overlay */}
        {confirmCloseOpen && (
          <div
            style={{ zIndex: LAYERS.CONFIRM_DIALOG }}
            onClick={() => setConfirmCloseOpen(false)}
            className="absolute inset-0 flex items-center justify-center bg-scrim/70 p-4 backdrop-blur-[3px]"
          >
            <div
              onClick={(e) => e.stopPropagation()}
              className="w-full max-w-[400px] space-y-3 rounded-[16px] border border-line-strong bg-elevated p-5 shadow-lm-lg"
            >
              <div className="text-[15px] font-semibold text-fg">有未保存的时间轴改动</div>
              <p className="text-[12px] leading-relaxed text-fg-muted">
                当前时间轴有尚未保存到画布节点的编辑内容，关闭前是否先保存草稿？
              </p>
              <div className="flex items-center justify-end gap-2 pt-2">
                <Button size="sm" variant="ghost" onClick={() => setConfirmCloseOpen(false)}>
                  继续剪辑
                </Button>
                <Button
                  size="sm"
                  variant="secondary"
                  onClick={() => {
                    setConfirmCloseOpen(false);
                    closeStoryboardPlayer();
                  }}
                >
                  放弃改动
                </Button>
                <Button
                  size="sm"
                  variant="primary"
                  loading={closingSaveBusy}
                  onClick={async () => {
                    setClosingSaveBusy(true);
                    const ok = await state.saveNow();
                    setClosingSaveBusy(false);
                    if (ok) {
                      setConfirmCloseOpen(false);
                      closeStoryboardPlayer();
                    } else {
                      setConfirmCloseOpen(false);
                    }
                  }}
                >
                  保存草稿并关闭
                </Button>
              </div>
            </div>
          </div>
        )}
      </div>
    </div>,
    document.body,
  );
}
