import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import {
  ArrowDown,
  ArrowUp,
  Captions,
  CheckCircle2,
  Clapperboard,
  Crosshair,
  Download,
  FileText,
  Music,
  Pause,
  Play,
  Plus,
  Printer,
  Repeat,
  SkipBack,
  SkipForward,
  Volume2,
  VolumeX,
  X,
} from 'lucide-react';
import {
  exportCanvasRoughCutApi,
  fetchCanvasDetail,
  type RoughCutExportResponse,
} from '@/api';
import {
  Badge,
  Button,
  Chip,
  IconButton,
  Input,
  SegmentedControl,
  Switch,
} from '@/components/ui';
import { useEscapeLayer } from '@/hooks/useEscapeLayer';
import { usePresence } from '@/hooks/usePresence';
import { LAYERS } from '@/lib/layers';
import { useAuthStore } from '@/store/useAuthStore';
import { runWithoutTemporalHistory, useCanvasStore } from '@/store/useCanvasStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import type { LumenEdge, LumenMediaNode, LumenNode } from '@/types/canvas';

const EMPTY_NODES: LumenNode[] = [];
const EMPTY_EDGES: LumenEdge[] = [];

export function isPlayableCanvasVideoNode(node: LumenNode): node is LumenMediaNode {
  if (node.type !== 'mediaNode' || node.hidden || node.data.modality !== 'video') {
    return false;
  }
  const url = node.data.output?.url || '';
  const mime = node.data.output?.mime_type || '';
  return (
    Boolean(url) &&
    (mime.startsWith('video/') ||
      /^blob:/i.test(url) ||
      /\.(mp4|mov|webm|m4v)(\?|$)/i.test(url))
  );
}

function isPlayableCanvasAudioNode(node: LumenNode): node is LumenMediaNode {
  return (
    node.type === 'mediaNode' &&
    !node.hidden &&
    node.data.modality === 'audio' &&
    Boolean(node.data.output?.url)
  );
}

function isCanvasTextNodeWithContent(node: LumenNode): node is LumenMediaNode {
  return (
    node.type === 'mediaNode' &&
    !node.hidden &&
    node.data.modality === 'text' &&
    Boolean((node.data.output?.text || node.data.prompt || '').trim())
  );
}

function isSubtitleLikeTextNode(node: LumenMediaNode): boolean {
  const title = (node.data.title || '').trim();
  const body = (node.data.output?.text || node.data.prompt || '').trim();
  return title.includes('字幕') || body.includes('-->') || body.includes('字幕');
}

interface ParsedSrtCue {
  startSec: number;
  endSec: number;
  text: string;
}

function parseSrtTimecodeToSeconds(raw: string): number | null {
  const m = raw
    .trim()
    .match(/^(?:(\d{1,2}):)?(\d{1,2}):(\d{1,2})(?:[,.](\d{1,3}))?$/);
  if (!m) return null;
  const hrs = Number(m[1] ?? 0);
  const mins = Number(m[2] ?? 0);
  const secs = Number(m[3] ?? 0);
  const msRaw = m[4] ?? '0';
  const ms = Number(msRaw.padEnd(3, '0'));
  return hrs * 3600 + mins * 60 + secs + ms / 1000;
}

function parseSrtCues(rawText: string): ParsedSrtCue[] {
  const normalized = rawText.replace(/\r\n/g, '\n').trim();
  if (!normalized) return [];
  const blocks = normalized.split(/\n\s*\n/);
  const cues: ParsedSrtCue[] = [];
  for (const block of blocks) {
    const lines = block
      .split('\n')
      .map((l) => l.trim())
      .filter(Boolean);
    if (lines.length === 0) continue;
    const arrowIdx = lines.findIndex((l) => l.includes('-->'));
    if (arrowIdx === -1) continue;
    const [startStr, endStr] = lines[arrowIdx].split('-->');
    const startSec = parseSrtTimecodeToSeconds(startStr ?? '');
    const endSec = parseSrtTimecodeToSeconds((endStr ?? '').trim().split(/\s+/)[0] ?? '');
    if (startSec === null || endSec === null || endSec <= startSec) continue;
    const text = lines.slice(arrowIdx + 1).join(' ').trim();
    if (text) {
      cues.push({ startSec, endSec, text });
    }
  }
  return cues;
}

function escapeHtml(raw: string): string {
  return raw
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

function escapeMarkdownTableCell(raw: string): string {
  return raw.replace(/\|/g, '\\|').replace(/\r?\n+/g, ' ').trim();
}

function resolveAbsoluteAssetUrl(rawUrl?: string | null): string {
  if (!rawUrl || !rawUrl.trim()) return '';
  if (rawUrl.startsWith('data:') || rawUrl.startsWith('blob:')) return rawUrl;
  try {
    return new URL(rawUrl, window.location.href).href;
  } catch {
    return rawUrl;
  }
}

function captureOffscreenVideoPosterDataUrl(videoUrl: string): Promise<string | null> {
  return new Promise((resolve) => {
    let settled = false;
    let vid: HTMLVideoElement | null = null;
    const finish = (res: string | null) => {
      if (settled) return;
      settled = true;
      window.clearTimeout(timer);
      if (vid) {
        vid.onloadedmetadata = null;
        vid.onloadeddata = null;
        vid.onseeked = null;
        vid.onerror = null;
        try {
          vid.pause();
          vid.removeAttribute('src');
          vid.load();
        } catch {
          // ignore media cleanup error
        }
        vid = null;
      }
      resolve(res);
    };
    const timer = window.setTimeout(() => finish(null), 1600);

    try {
      const videoEl = document.createElement('video');
      vid = videoEl;
      videoEl.crossOrigin = 'anonymous';
      videoEl.muted = true;
      videoEl.playsInline = true;
      videoEl.preload = 'auto';

      videoEl.onloadedmetadata = () => {
        const dur = Number.isFinite(videoEl.duration) && videoEl.duration > 0 ? videoEl.duration : 1;
        try {
          videoEl.currentTime = Math.min(0.12, dur * 0.15);
        } catch {
          finish(null);
        }
      };

      videoEl.onseeked = () => {
        try {
          const vw = videoEl.videoWidth || 640;
          const vh = videoEl.videoHeight || 360;
          const scale = Math.min(1, 640 / Math.max(vw, 1));
          const cvs = document.createElement('canvas');
          cvs.width = Math.max(32, Math.round(vw * scale));
          cvs.height = Math.max(18, Math.round(vh * scale));
          const ctx = cvs.getContext('2d');
          if (!ctx) {
            finish(null);
            return;
          }
          ctx.drawImage(videoEl, 0, 0, cvs.width, cvs.height);
          finish(cvs.toDataURL('image/jpeg', 0.86));
        } catch {
          finish(null);
        }
      };

      videoEl.onerror = () => finish(null);
      videoEl.src = resolveAbsoluteAssetUrl(videoUrl);
    } catch {
      finish(null);
    }
  });
}

function compareNodePosition(a: LumenMediaNode, b: LumenMediaNode): number {
  const dx = a.position.x - b.position.x;
  if (Math.abs(dx) > 24) return dx;
  const dy = a.position.y - b.position.y;
  if (Math.abs(dy) > 1) return dy;
  return a.id.localeCompare(b.id);
}

/**
 * Order video nodes along directed canvas edges (including transitive paths across intermediate nodes),
 * breaking ties by spatial position (position.x, position.y).
 */
export function orderVideoNodesTopologically(
  videoNodes: LumenMediaNode[],
  allEdges: LumenEdge[],
): LumenMediaNode[] {
  if (videoNodes.length <= 1) return [...videoNodes];

  const byId = new Map(videoNodes.map((n) => [n.id, n]));
  const videoIdSet = new Set(videoNodes.map((n) => n.id));

  // Build full graph adjacency for transitive reachability between video shots
  const rawAdj = new Map<string, string[]>();
  for (const e of allEdges) {
    if (!e.source || !e.target || e.source === e.target) continue;
    const list = rawAdj.get(e.source) ?? [];
    list.push(e.target);
    rawAdj.set(e.source, list);
  }

  const dagAdj = new Map<string, Set<string>>();
  const inDeg = new Map<string, number>();
  for (const n of videoNodes) {
    dagAdj.set(n.id, new Set());
    inDeg.set(n.id, 0);
  }

  const canReachInDag = (fromId: string, targetId: string): boolean => {
    const seen = new Set<string>([fromId]);
    const stack = [fromId];
    while (stack.length > 0) {
      const cur = stack.pop()!;
      if (cur === targetId) return true;
      for (const nxt of dagAdj.get(cur) ?? []) {
        if (!seen.has(nxt)) {
          seen.add(nxt);
          stack.push(nxt);
        }
      }
    }
    return false;
  };

  // Discover direct or transitive upstream -> downstream relationships between video nodes
  const sortedCandidates = [...videoNodes].sort(compareNodePosition);
  for (const srcNode of sortedCandidates) {
    const visited = new Set<string>([srcNode.id]);
    const queue = [...(rawAdj.get(srcNode.id) ?? [])];
    while (queue.length > 0) {
      const cur = queue.shift()!;
      if (visited.has(cur)) continue;
      visited.add(cur);
      if (videoIdSet.has(cur) && cur !== srcNode.id) {
        // Avoid introducing cycles if canvas edges loop back
        if (!canReachInDag(cur, srcNode.id) && !dagAdj.get(srcNode.id)?.has(cur)) {
          dagAdj.get(srcNode.id)?.add(cur);
          inDeg.set(cur, (inDeg.get(cur) ?? 0) + 1);
        }
        // Stop traversing past another video shot so chains stay clean
        continue;
      }
      for (const nxt of rawAdj.get(cur) ?? []) {
        if (!visited.has(nxt)) queue.push(nxt);
      }
    }
  }

  const ready = videoNodes
    .filter((n) => (inDeg.get(n.id) ?? 0) === 0)
    .sort(compareNodePosition);

  const ordered: LumenMediaNode[] = [];
  const emitted = new Set<string>();

  while (ready.length > 0) {
    const cur = ready.shift()!;
    if (emitted.has(cur.id)) continue;
    emitted.add(cur.id);
    ordered.push(cur);

    let pushed = false;
    for (const nxtId of dagAdj.get(cur.id) ?? []) {
      const nextDeg = (inDeg.get(nxtId) ?? 1) - 1;
      inDeg.set(nxtId, nextDeg);
      if (nextDeg === 0 && !emitted.has(nxtId)) {
        const nxtNode = byId.get(nxtId);
        if (nxtNode) {
          ready.push(nxtNode);
          pushed = true;
        }
      }
    }
    if (pushed) {
      ready.sort(compareNodePosition);
    }
  }

  if (ordered.length < videoNodes.length) {
    const leftovers = videoNodes
      .filter((n) => !emitted.has(n.id))
      .sort(compareNodePosition);
    ordered.push(...leftovers);
  }

  return ordered;
}

function formatDurationClock(sec: number): string {
  const safe = Math.max(0, Math.round(sec));
  const m = Math.floor(safe / 60);
  const s = safe % 60;
  return `${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`;
}

function formatBytesSize(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes <= 0) return '';
  if (bytes >= 1024 * 1024) {
    return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
  }
  return `${Math.max(1, Math.round(bytes / 1024))} KB`;
}

function estimateClipDuration(node: LumenMediaNode, measuredMap: Record<string, number>): number {
  const measured = measuredMap[node.id];
  if (typeof measured === 'number' && Number.isFinite(measured) && measured > 0) {
    return measured;
  }
  const outDur = Number(node.data.output?.duration);
  if (Number.isFinite(outDur) && outDur > 0) return outDur;
  const paramDur = Number(node.data.params?.duration);
  if (Number.isFinite(paramDur) && paramDur > 0) return paramDur;
  return 5;
}

function resolveShotAspectRatio(node: LumenMediaNode): string {
  const outRatio = node.data.output?.ratio;
  if (typeof outRatio === 'string' && outRatio.trim()) return outRatio.trim();
  const paramRatio = node.data.params?.ratio;
  if (typeof paramRatio === 'string' && paramRatio.trim()) return paramRatio.trim();
  return '16:9';
}

export function StoryboardPlayerModal() {
  const storyboardOpen = useRuntimeStore((s) => s.storyboardOpen);
  const initialNodeIds = useRuntimeStore((s) => s.storyboardInitialNodeIds);
  const closeStoryboardPlayer = useRuntimeStore((s) => s.closeStoryboardPlayer);
  const showToast = useRuntimeStore((s) => s.showToast);
  const setComposerBanner = useRuntimeStore((s) => s.setComposerBanner);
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

  const presence = usePresence(storyboardOpen, 200);

  const [sequenceIds, setSequenceIds] = useState<string[]>([]);
  const [activeShotIdx, setActiveShotIdx] = useState(0);
  const [isPlaying, setIsPlaying] = useState(false);
  const [loopPlayback, setLoopPlayback] = useState(false);
  const [muteClipNativeAudio, setMuteClipNativeAudio] = useState(false);
  const [showSubtitles, setShowSubtitles] = useState(true);
  const [selectedAudioId, setSelectedAudioId] = useState<string>('');
  const [selectedSubtitleId, setSelectedSubtitleId] = useState<string>('');
  const [measuredDurations, setMeasuredDurations] = useState<Record<string, number>>({});
  const [shotCurrentTime, setShotCurrentTime] = useState(0);
  const shotCurrentTimeRef = useRef(0);
  const [addShotPickerOpen, setAddShotPickerOpen] = useState(false);

  // Rough-cut MP4 export state
  const [exportResolution, setExportResolution] = useState<'720p' | '1080p'>('720p');
  const [exportTitle, setExportTitle] = useState('');
  const [saveToCanvas, setSaveToCanvas] = useState(true);
  const [exporting, setExporting] = useState(false);
  const [preparingPdf, setPreparingPdf] = useState(false);
  const [exportResult, setExportResult] = useState<RoughCutExportResponse | null>(null);
  const [exportError, setExportError] = useState<string | null>(null);

  const videoRef = useRef<HTMLVideoElement | null>(null);
  const bgmAudioRef = useRef<HTMLAudioElement | null>(null);
  const autoAdvancePlayRef = useRef(false);
  const backdropPointerDownRef = useRef(false);
  const addShotPickerRef = useRef<HTMLDivElement | null>(null);

  useEscapeLayer(
    storyboardOpen,
    () => {
      if (addShotPickerOpen) {
        setAddShotPickerOpen(false);
        return true;
      }
      if (!exporting && !preparingPdf) {
        closeStoryboardPlayer();
      }
      return true;
    },
    LAYERS.MODAL,
  );

  const allPlayableVideos = useMemo(
    () => nodes.filter(isPlayableCanvasVideoNode),
    [nodes],
  );
  const videoById = useMemo(
    () => new Map(allPlayableVideos.map((n) => [n.id, n])),
    [allPlayableVideos],
  );
  const audioNodes = useMemo(
    () => nodes.filter(isPlayableCanvasAudioNode),
    [nodes],
  );
  const subtitleTextNodes = useMemo(() => {
    const list = nodes.filter(isCanvasTextNodeWithContent);
    return [...list].sort((a, b) => {
      const aSub = isSubtitleLikeTextNode(a) ? 0 : 1;
      const bSub = isSubtitleLikeTextNode(b) ? 0 : 1;
      return aSub - bSub;
    });
  }, [nodes]);

  // Initialize sequence & defaults whenever modal opens
  useEffect(() => {
    if (!storyboardOpen) {
      backdropPointerDownRef.current = false;
      shotCurrentTimeRef.current = 0;
      setIsPlaying(false);
      autoAdvancePlayRef.current = false;
      bgmAudioRef.current?.pause();
      videoRef.current?.pause();
      return;
    }

    backdropPointerDownRef.current = false;
    const curState = useCanvasStore.getState();
    const curVideos = curState.nodes.filter(isPlayableCanvasVideoNode);
    const curAudios = curState.nodes.filter(isPlayableCanvasAudioNode);
    const curTexts = curState.nodes.filter(isCanvasTextNodeWithContent);
    const initSet = new Set(initialNodeIds);

    const pickedVideos =
      initSet.size > 0 ? curVideos.filter((n) => initSet.has(n.id)) : [];
    const targetVideos = pickedVideos.length > 0 ? pickedVideos : curVideos;
    const ordered = orderVideoNodesTopologically(targetVideos, curState.edges);

    const pickedAudio = curAudios.find((a) => initSet.has(a.id));
    const pickedSubtitle = curTexts.find((t) => initSet.has(t.id) && isSubtitleLikeTextNode(t));

    setSequenceIds(ordered.map((n) => n.id));
    setActiveShotIdx(0);
    shotCurrentTimeRef.current = 0;
    setShotCurrentTime(0);
    setIsPlaying(true);
    autoAdvancePlayRef.current = true;
    setSelectedAudioId(pickedAudio?.id ?? '');
    setSelectedSubtitleId(pickedSubtitle?.id ?? '');
    setMuteClipNativeAudio(Boolean(pickedAudio));
    setAddShotPickerOpen(false);
    const latestCanvasTitle =
      curState.canvases.find((c) => c.id === curState.activeCanvasId)?.title || '';
    setExportResolution('720p');
    setExportTitle(`${latestCanvasTitle || '分镜'} · 粗剪成片`);
    setSaveToCanvas(Boolean(curState.canEditActiveCanvas));
    setExporting(false);
    setPreparingPdf(false);
    setExportResult(null);
    setExportError(null);
  }, [storyboardOpen, initialNodeIds]);

  useEffect(() => {
    if (!canEditActiveCanvas) {
      setSaveToCanvas(false);
    }
  }, [canEditActiveCanvas]);

  const sequenceNodes = useMemo(() => {
    const list: LumenMediaNode[] = [];
    for (const id of sequenceIds) {
      const nd = videoById.get(id);
      if (nd) list.push(nd);
    }
    return list;
  }, [sequenceIds, videoById]);

  const remainingVideos = useMemo(() => {
    const inSeq = new Set(sequenceIds);
    return orderVideoNodesTopologically(
      allPlayableVideos.filter((v) => !inSeq.has(v.id)),
      edges,
    );
  }, [allPlayableVideos, edges, sequenceIds]);

  useEffect(() => {
    if (remainingVideos.length === 0 && addShotPickerOpen) {
      setAddShotPickerOpen(false);
    }
  }, [remainingVideos.length, addShotPickerOpen]);

  useEffect(() => {
    if (!addShotPickerOpen) return;
    const onPointerDown = (e: PointerEvent) => {
      const wrap = addShotPickerRef.current;
      if (wrap && e.target instanceof Node && !wrap.contains(e.target)) {
        setAddShotPickerOpen(false);
      }
    };
    document.addEventListener('pointerdown', onPointerDown, true);
    return () => document.removeEventListener('pointerdown', onPointerDown, true);
  }, [addShotPickerOpen]);

  const safeShotIdx =
    sequenceNodes.length === 0
      ? 0
      : Math.min(Math.max(0, activeShotIdx), sequenceNodes.length - 1);
  const currentShot = sequenceNodes[safeShotIdx] ?? null;

  const selectedAudioNode = useMemo(
    () => audioNodes.find((a) => a.id === selectedAudioId) ?? null,
    [audioNodes, selectedAudioId],
  );
  const selectedSubtitleNode = useMemo(
    () => subtitleTextNodes.find((t) => t.id === selectedSubtitleId) ?? null,
    [subtitleTextNodes, selectedSubtitleId],
  );
  const parsedSubtitleCues = useMemo(() => {
    if (!selectedSubtitleNode) return [];
    const raw = selectedSubtitleNode.data.output?.text || selectedSubtitleNode.data.prompt || '';
    return parseSrtCues(raw);
  }, [selectedSubtitleNode]);

  // Cumulative start offsets & total duration
  const { shotStartOffsets, totalDuration } = useMemo(() => {
    const offsets: number[] = [];
    let acc = 0;
    for (const nd of sequenceNodes) {
      offsets.push(acc);
      acc += estimateClipDuration(nd, measuredDurations);
    }
    return { shotStartOffsets: offsets, totalDuration: acc };
  }, [measuredDurations, sequenceNodes]);

  const globalElapsed = (shotStartOffsets[safeShotIdx] ?? 0) + shotCurrentTime;
  const globalProgressPct =
    totalDuration > 0 ? Math.min(100, Math.max(0, (globalElapsed / totalDuration) * 100)) : 0;

  const syncBgmPlayback = useCallback(
    (play: boolean, targetGlobalTime?: number) => {
      const audioEl = bgmAudioRef.current;
      if (!audioEl || !selectedAudioNode?.data.output?.url) return;
      if (!play) {
        audioEl.pause();
        return;
      }
      if (typeof targetGlobalTime === 'number' && Number.isFinite(targetGlobalTime)) {
        const dur =
          Number.isFinite(audioEl.duration) && audioEl.duration > 0 ? audioEl.duration : 0;
        const seekTo = dur > 0 ? targetGlobalTime % dur : targetGlobalTime;
        if (Math.abs(audioEl.currentTime - seekTo) > 0.35) {
          try {
            audioEl.currentTime = seekTo;
          } catch {
            // ignore unbuffered seek error
          }
        }
      }
      void audioEl.play().catch(() => {});
    },
    [selectedAudioNode],
  );

  const isPlayingRef = useRef(isPlaying);
  isPlayingRef.current = isPlaying;
  const shotStartOffsetsRef = useRef(shotStartOffsets);
  shotStartOffsetsRef.current = shotStartOffsets;
  const safeShotIdxRef = useRef(safeShotIdx);
  safeShotIdxRef.current = safeShotIdx;
  const syncBgmPlaybackRef = useRef(syncBgmPlayback);
  syncBgmPlaybackRef.current = syncBgmPlayback;

  // Auto-play active shot ONLY when opening or switching shots (never on pause/resume, reordering, or loadedmetadata updates!)
  const currentShotId = currentShot?.id ?? null;
  useEffect(() => {
    if (!storyboardOpen || !currentShotId) return;
    const vid = videoRef.current;
    if (!vid) return;
    shotCurrentTimeRef.current = 0;
    setShotCurrentTime(0);
    if (autoAdvancePlayRef.current || isPlayingRef.current) {
      autoAdvancePlayRef.current = false;
      vid.currentTime = 0;
      void vid
        .play()
        .then(() => {
          setIsPlaying(true);
          syncBgmPlaybackRef.current(
            true,
            shotStartOffsetsRef.current[safeShotIdxRef.current] ?? 0,
          );
        })
        .catch(() => {
          setIsPlaying(false);
          syncBgmPlaybackRef.current(false);
        });
    }
  }, [storyboardOpen, currentShotId]);

  // Sync audio track change (without re-firing 60Hz on shotCurrentTime ticks)
  useEffect(() => {
    const audioEl = bgmAudioRef.current;
    if (!audioEl) return;
    if (!selectedAudioNode?.data.output?.url) {
      audioEl.pause();
      return;
    }
    if (isPlaying) {
      syncBgmPlayback(true, (shotStartOffsets[safeShotIdx] ?? 0) + shotCurrentTimeRef.current);
    }
  }, [isPlaying, safeShotIdx, selectedAudioNode, shotStartOffsets, syncBgmPlayback]);

  const togglePlayPause = useCallback(() => {
    const vid = videoRef.current;
    if (!vid || !currentShot) return;
    if (vid.paused) {
      void vid
        .play()
        .then(() => {
          setIsPlaying(true);
          syncBgmPlayback(true, (shotStartOffsets[safeShotIdx] ?? 0) + vid.currentTime);
        })
        .catch(() => {});
    } else {
      vid.pause();
      setIsPlaying(false);
      syncBgmPlayback(false);
    }
  }, [currentShot, safeShotIdx, shotStartOffsets, syncBgmPlayback]);

  const jumpToShot = useCallback(
    (idx: number, keepPlaying = isPlaying) => {
      if (sequenceNodes.length === 0) return;
      const clamped = Math.max(0, Math.min(idx, sequenceNodes.length - 1));
      autoAdvancePlayRef.current = keepPlaying;
      setActiveShotIdx(clamped);
      shotCurrentTimeRef.current = 0;
      setShotCurrentTime(0);
      if (clamped === safeShotIdx && videoRef.current) {
        videoRef.current.currentTime = 0;
        if (keepPlaying) {
          void videoRef.current.play().catch(() => {});
          syncBgmPlayback(true, shotStartOffsets[clamped] ?? 0);
        }
      }
    },
    [isPlaying, safeShotIdx, sequenceNodes.length, shotStartOffsets, syncBgmPlayback],
  );

  const handleShotEnded = () => {
    if (safeShotIdx < sequenceNodes.length - 1) {
      autoAdvancePlayRef.current = true;
      setActiveShotIdx(safeShotIdx + 1);
      return;
    }
    if (loopPlayback && sequenceNodes.length > 0) {
      jumpToShot(0, true);
      return;
    }
    setIsPlaying(false);
    syncBgmPlayback(false);
  };

  const handleMoveShot = (idx: number, dir: -1 | 1) => {
    const target = idx + dir;
    if (target < 0 || target >= sequenceIds.length) return;
    const currentId = sequenceNodes[safeShotIdx]?.id;
    const next = [...sequenceIds];
    const [moved] = next.splice(idx, 1);
    next.splice(target, 0, moved);
    setSequenceIds(next);
    if (currentId) {
      const nextActive = next.indexOf(currentId);
      if (nextActive >= 0) setActiveShotIdx(nextActive);
    }
  };

  const handleRemoveShot = (idToRemove: string) => {
    if (sequenceIds.length <= 1) return;
    const next = sequenceIds.filter((id) => id !== idToRemove);
    setSequenceIds(next);
    if (safeShotIdx >= next.length) {
      setActiveShotIdx(Math.max(0, next.length - 1));
    }
  };

  const handleAppendShot = (nodeIdToAdd: string) => {
    if (sequenceIds.includes(nodeIdToAdd)) return;
    setSequenceIds((prev) => [...prev, nodeIdToAdd]);
    setAddShotPickerOpen(false);
  };

  // Keyboard shortcuts inside modal
  useEffect(() => {
    if (!storyboardOpen) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.metaKey || e.ctrlKey || e.altKey || e.defaultPrevented) return;
      const target = e.target as HTMLElement | null;
      const inInput =
        target instanceof HTMLInputElement ||
        target instanceof HTMLTextAreaElement ||
        target instanceof HTMLSelectElement ||
        Boolean(target?.isContentEditable);
      if (inInput) return;
      if (e.key === ' ') {
        e.preventDefault();
        togglePlayPause();
      } else if (e.key === 'ArrowRight') {
        e.preventDefault();
        if (safeShotIdx < sequenceNodes.length - 1) jumpToShot(safeShotIdx + 1, isPlaying);
      } else if (e.key === 'ArrowLeft') {
        e.preventDefault();
        if (safeShotIdx > 0) jumpToShot(safeShotIdx - 1, isPlaying);
      }
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [
    isPlaying,
    jumpToShot,
    safeShotIdx,
    sequenceNodes.length,
    storyboardOpen,
    togglePlayPause,
  ]);

  const handleExportRoughCut = async () => {
    if (!isAuthenticated || !activeCanvasId || sequenceNodes.length === 0 || exporting) return;
    const originCanvasId = activeCanvasId;
    setExporting(true);
    setExportError(null);
    setExportResult(null);
    try {
      const cleanTitle = exportTitle.trim() || `${canvasTitle || '分镜'} · 粗剪成片`;
      const res = await exportCanvasRoughCutApi(originCanvasId, {
        video_node_ids: sequenceNodes.map((n) => n.id),
        audio_node_id: selectedAudioId || null,
        subtitle_node_id: selectedSubtitleId || null,
        resolution: exportResolution,
        save_to_canvas: canEditActiveCanvas ? saveToCanvas : false,
        title: cleanTitle,
      });
      if (useCanvasStore.getState().activeCanvasId !== originCanvasId) return;
      setExportResult(res);

      if (res.node_id) {
        try {
          const detail = await fetchCanvasDetail(originCanvasId);
          if (useCanvasStore.getState().activeCanvasId !== originCanvasId) return;
          upsertServerNodesAndEdges(
            (detail.nodes ?? []) as unknown as Record<string, unknown>[],
            (detail.edges ?? []) as unknown as Record<string, unknown>[],
          );
        } catch {
          // SSE stream will also deliver node updates if available
        }
      }

      if (useCanvasStore.getState().activeCanvasId !== originCanvasId) return;
      const summaryMsg = res.node_id
        ? `已合成 ${res.clip_count} 镜粗剪成片（${res.duration_seconds.toFixed(1)}s），并生成画布视频节点`
        : `已合成 ${res.clip_count} 镜粗剪成片（${res.duration_seconds.toFixed(1)}s），可直接下载 MP4`;
      showToast(summaryMsg, 'success');
      setComposerBanner({ kind: 'delivered', agentText: summaryMsg });
    } catch (err) {
      if (useCanvasStore.getState().activeCanvasId !== originCanvasId) return;
      const msg = err instanceof Error ? err.message : '粗剪合成导出失败';
      setExportError(msg);
      showToast(msg, 'warning');
    } finally {
      setExporting(false);
    }
  };

  const handleDownloadMarkdownSheet = () => {
    if (sequenceNodes.length === 0) return;
    const sheetTitle = exportTitle.trim() || `${canvasTitle || '分镜'} · 分镜脚本`;
    const cleanFileBase = (canvasTitle || '分镜').replace(/[\\/:*?"<>|]/g, '_').trim() || '分镜';
    const exportedAt = new Date().toLocaleString('zh-CN', { hour12: false });

    const lines: string[] = [];
    lines.push(`# ${sheetTitle}`);
    lines.push('');
    lines.push(`- **所属画布**：${canvasTitle || '未命名画布'}`);
    lines.push(`- **镜头总数**：${sequenceNodes.length} 镜`);
    lines.push(`- **预计总时长**：${formatDurationClock(totalDuration)}（约 ${totalDuration.toFixed(1)}s）`);
    lines.push(`- **导出时间**：${exportedAt}`);
    if (selectedAudioNode) {
      lines.push(`- **挂载音轨**：${selectedAudioNode.data.title || '音频节点'}`);
    }
    if (selectedSubtitleNode) {
      lines.push(`- **台词字幕节点**：${selectedSubtitleNode.data.title || '字幕节点'}`);
    }
    lines.push('');
    lines.push('## 分镜总览表');
    lines.push('');
    lines.push('| 镜号 | 标题 | 时长 | 画幅 | 画面与运镜提示词 |');
    lines.push('| --- | --- | --- | --- | --- |');

    sequenceNodes.forEach((shot, idx) => {
      const numStr = `#${String(idx + 1).padStart(2, '0')}`;
      const title = escapeMarkdownTableCell(shot.data.title || `镜头 ${idx + 1}`);
      const dur = `${estimateClipDuration(shot, measuredDurations).toFixed(1)}s`;
      const ratio = escapeMarkdownTableCell(resolveShotAspectRatio(shot));
      const prompt = escapeMarkdownTableCell(shot.data.prompt || '—');
      lines.push(`| ${numStr} | ${title} | ${dur} | ${ratio} | ${prompt} |`);
    });

    lines.push('');
    lines.push('## 逐镜创作明细');
    lines.push('');

    sequenceNodes.forEach((shot, idx) => {
      const startSec = shotStartOffsets[idx] ?? 0;
      const dur = estimateClipDuration(shot, measuredDurations);
      const endSec = startSec + dur;
      const ratio = resolveShotAspectRatio(shot);
      const modelId = shot.data.output?.model_id || shot.data.model || '默认视频模型';
      lines.push(
        `### 镜头 ${String(idx + 1).padStart(2, '0')} · ${shot.data.title || `镜头 ${idx + 1}`}`,
      );
      lines.push(
        `- **时间码**：\`${formatDurationClock(startSec)} – ${formatDurationClock(endSec)}\`（${dur.toFixed(1)}s）`,
      );
      lines.push(`- **画幅 / 模型**：${ratio} · ${modelId}`);
      if (shot.data.prompt?.trim()) {
        lines.push(`- **画面与运镜提示词**：${shot.data.prompt.trim()}`);
      }
      lines.push('');
    });

    if (selectedAudioNode || selectedSubtitleNode) {
      lines.push('## 音轨与台词字幕信息');
      lines.push('');
      if (selectedAudioNode) {
        lines.push(`- **配音 / 配乐节点**：${selectedAudioNode.data.title || '音频节点'}`);
        if (selectedAudioNode.data.prompt?.trim()) {
          lines.push(`  - 音轨描述：${selectedAudioNode.data.prompt.trim()}`);
        }
      }
      if (selectedSubtitleNode) {
        const subText = (
          selectedSubtitleNode.data.output?.text ||
          selectedSubtitleNode.data.prompt ||
          ''
        ).trim();
        lines.push(`- **字幕文本节点**：${selectedSubtitleNode.data.title || '字幕节点'}`);
        if (subText) {
          lines.push('');
          lines.push('```text');
          lines.push(subText);
          lines.push('```');
        }
      }
      lines.push('');
    }

    const blob = new Blob([lines.join('\n')], { type: 'text/markdown;charset=utf-8' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = `${cleanFileBase}_分镜脚本.md`;
    document.body.appendChild(a);
    a.click();
    a.remove();
    window.setTimeout(() => URL.revokeObjectURL(url), 1500);
    showToast('已下载 Markdown 分镜脚本', 'success');
  };

  const handlePrintPdfStoryboardSheet = async () => {
    if (sequenceNodes.length === 0 || preparingPdf) return;
    setPreparingPdf(true);
    try {
      const posterUrls = await Promise.all(
        sequenceNodes.map(async (shot) => {
          const rawThumb =
            shot.data.output?.thumbnail_url || shot.data.output?.first_frame_url || '';
          const isStaticThumb =
            Boolean(rawThumb) && !/\.(mp4|mov|webm|m4v)(\?|$)/i.test(rawThumb);
          if (isStaticThumb) {
            return resolveAbsoluteAssetUrl(rawThumb);
          }
          const vidUrl = shot.data.output?.url || '';
          if (vidUrl) {
            const captured = await captureOffscreenVideoPosterDataUrl(vidUrl);
            if (captured) return captured;
          }
          return '';
        }),
      );

      const sheetTitle = exportTitle.trim() || `${canvasTitle || '分镜'} · 图文分镜表`;
      const exportedAt = new Date().toLocaleString('zh-CN', { hour12: false });
      const originBase = escapeHtml(`${window.location.origin}/`);
      const subtitleExcerpt = selectedSubtitleNode
        ? (selectedSubtitleNode.data.output?.text || selectedSubtitleNode.data.prompt || '').trim()
        : '';

      const shotCardsHtml = sequenceNodes
        .map((shot, idx) => {
          const shotNo = String(idx + 1).padStart(2, '0');
          const startSec = shotStartOffsets[idx] ?? 0;
          const dur = estimateClipDuration(shot, measuredDurations);
          const endSec = startSec + dur;
          const title = escapeHtml(shot.data.title || `镜头 ${idx + 1}`);
          const ratio = escapeHtml(resolveShotAspectRatio(shot));
          const timeRange = escapeHtml(
            `${formatDurationClock(startSec)} – ${formatDurationClock(endSec)} (${dur.toFixed(1)}s)`,
          );
          const prompt = escapeHtml(shot.data.prompt?.trim() || '（未填写画面提示词）');
          const poster = posterUrls[idx] ? escapeHtml(posterUrls[idx]) : '';

          const mediaHtml = poster
            ? `<img src="${poster}" alt="SHOT ${shotNo}" class="shot-img" />`
            : `<div class="shot-placeholder"><span>SHOT ${shotNo}</span></div>`;

          return `
            <article class="shot-card">
              <div class="shot-thumb-wrap">
                ${mediaHtml}
                <span class="shot-badge">#${shotNo}</span>
              </div>
              <div class="shot-body">
                <div class="shot-head">
                  <h3 class="shot-title">${title}</h3>
                  <div class="shot-meta">
                    <span class="pill">${timeRange}</span>
                    <span class="pill">${ratio}</span>
                  </div>
                </div>
                <p class="shot-prompt">${prompt}</p>
              </div>
            </article>
          `;
        })
        .join('\n');

      const audioSubMetaHtml =
        selectedAudioNode || selectedSubtitleNode
          ? `
            <section class="appendix">
              <h2>音轨与台词字幕配置</h2>
              ${
                selectedAudioNode
                  ? `<p><strong>配音 / 音乐音轨：</strong>${escapeHtml(selectedAudioNode.data.title || '音频节点')}</p>`
                  : ''
              }
              ${
                selectedSubtitleNode
                  ? `<p><strong>字幕节点：</strong>${escapeHtml(selectedSubtitleNode.data.title || '字幕节点')}</p>${
                      subtitleExcerpt
                        ? `<pre class="sub-box">${escapeHtml(subtitleExcerpt)}</pre>`
                        : ''
                    }`
                  : ''
              }
            </section>
          `
          : '';

      const htmlDoc = `<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <base href="${originBase}" />
  <title>${escapeHtml(sheetTitle)}</title>
  <style>
    @page { size: A4 portrait; margin: 12mm; }
    * { box-sizing: border-box; -webkit-print-color-adjust: exact; print-color-adjust: exact; }
    body {
      margin: 0;
      padding: 24px 28px 40px;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", sans-serif;
      color: #15171b;
      background: #f8f8f6;
    }
    .sheet {
      max-width: 920px;
      margin: 0 auto;
      background: #ffffff;
      border: 1px solid #e5e7eb;
      border-radius: 16px;
      padding: 28px 30px;
    }
    .toolbar {
      max-width: 920px;
      margin: 0 auto 14px;
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 12px;
    }
    .print-btn {
      appearance: none;
      border: 0;
      border-radius: 999px;
      background: #111318;
      color: #ffffff;
      font-size: 13px;
      font-weight: 600;
      padding: 8px 18px;
      cursor: pointer;
    }
    .sheet-header {
      display: flex;
      justify-content: space-between;
      align-items: flex-start;
      gap: 16px;
      padding-bottom: 16px;
      border-bottom: 2px solid #15171b;
      margin-bottom: 20px;
    }
    .sheet-header h1 {
      margin: 0 0 6px;
      font-size: 20px;
      letter-spacing: -0.02em;
    }
    .subline {
      margin: 0;
      font-size: 12px;
      color: #5c6069;
    }
    .summary-pills {
      display: flex;
      flex-wrap: wrap;
      gap: 6px;
      justify-content: flex-end;
    }
    .pill {
      display: inline-block;
      padding: 3px 9px;
      border-radius: 6px;
      background: #efefec;
      border: 1px solid #e5e7eb;
      font-size: 11px;
      font-weight: 600;
      color: #374151;
      white-space: nowrap;
      font-variant-numeric: tabular-nums;
    }
    .shot-list {
      display: flex;
      flex-direction: column;
      gap: 12px;
    }
    .shot-card {
      display: grid;
      grid-template-columns: 220px 1fr;
      gap: 16px;
      border: 1px solid #e5e7eb;
      border-radius: 12px;
      padding: 12px;
      background: #ffffff;
      break-inside: avoid;
      page-break-inside: avoid;
    }
    .shot-thumb-wrap {
      position: relative;
      width: 100%;
      aspect-ratio: 16 / 9;
      border-radius: 8px;
      overflow: hidden;
      background: #0b0c0f;
      border: 1px solid #e5e7eb;
    }
    .shot-img {
      width: 100%;
      height: 100%;
      object-fit: cover;
      display: block;
    }
    .shot-placeholder {
      width: 100%;
      height: 100%;
      display: flex;
      align-items: center;
      justify-content: center;
      background: linear-gradient(135deg, #101115 0%, #1b1d23 100%);
      color: #a3a6ae;
      font-size: 12px;
      font-weight: 700;
      letter-spacing: 0.08em;
    }
    .shot-badge {
      position: absolute;
      top: 6px;
      left: 6px;
      padding: 2px 7px;
      border-radius: 6px;
      background: rgba(11, 12, 15, 0.78);
      color: #ffffff;
      font-size: 11px;
      font-weight: 700;
      font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
      font-variant-numeric: tabular-nums;
    }
    .shot-body {
      display: flex;
      flex-direction: column;
      gap: 8px;
      min-width: 0;
    }
    .shot-head {
      display: flex;
      justify-content: space-between;
      align-items: flex-start;
      gap: 8px;
      flex-wrap: wrap;
    }
    .shot-title {
      margin: 0;
      font-size: 14px;
      font-weight: 700;
      color: #15171b;
    }
    .shot-meta {
      display: flex;
      gap: 6px;
      flex-wrap: wrap;
    }
    .shot-prompt {
      margin: 0;
      font-size: 12px;
      line-height: 1.6;
      color: #374151;
      white-space: pre-wrap;
      word-break: break-word;
    }
    .appendix {
      margin-top: 20px;
      padding-top: 14px;
      border-top: 1px solid #e5e7eb;
      font-size: 12px;
      color: #374151;
      break-inside: avoid;
    }
    .appendix h2 {
      margin: 0 0 8px;
      font-size: 14px;
      color: #15171b;
    }
    .sub-box {
      margin: 8px 0 0;
      padding: 10px 12px;
      border-radius: 8px;
      background: #f8f8f6;
      border: 1px solid #e5e7eb;
      font-size: 11px;
      line-height: 1.5;
      white-space: pre-wrap;
      word-break: break-word;
    }
    @media print {
      body { background: #ffffff; padding: 0; }
      .no-print { display: none !important; }
      .sheet { border: 0; border-radius: 0; padding: 0; max-width: none; }
    }
  </style>
</head>
<body>
  <div class="toolbar no-print">
    <span class="subline">提示：在打印面板中选择「另存为 PDF」即可导出高清图文分镜单</span>
    <button type="button" class="print-btn" onclick="window.print()">打印 / 另存为 PDF</button>
  </div>
  <main class="sheet">
    <header class="sheet-header">
      <div>
        <h1>${escapeHtml(sheetTitle)}</h1>
        <p class="subline">画布：${escapeHtml(canvasTitle || '当前画布')} · 导出于 ${escapeHtml(exportedAt)}</p>
      </div>
      <div class="summary-pills">
        <span class="pill">共 ${sequenceNodes.length} 镜</span>
        <span class="pill">总时长 ${escapeHtml(formatDurationClock(totalDuration))}</span>
      </div>
    </header>
    <section class="shot-list">
      ${shotCardsHtml}
    </section>
    ${audioSubMetaHtml}
  </main>
  <script>
    (function () {
      var printed = false;
      function triggerPrint() {
        if (printed) return;
        printed = true;
        window.focus();
        window.print();
      }
      window.addEventListener('load', function () {
        setTimeout(triggerPrint, 280);
      });
      setTimeout(triggerPrint, 1200);
    })();
  </script>
</body>
</html>`;

      const htmlBlob = new Blob([htmlDoc], { type: 'text/html;charset=utf-8' });
      const blobUrl = URL.createObjectURL(htmlBlob);
      const win = window.open(blobUrl, '_blank');
      if (!win) {
        URL.revokeObjectURL(blobUrl);
        showToast('浏览器拦截了打印预览窗口，请允许当前站点弹出窗口后重试', 'warning');
      } else {
        window.setTimeout(() => URL.revokeObjectURL(blobUrl), 60_000);
      }
    } finally {
      setPreparingPdf(false);
    }
  };

  const handleLocateExportedNode = () => {
    const nid = exportResult?.node_id;
    if (!nid) return;
    closeStoryboardPlayer();
    runWithoutTemporalHistory(() => {
      useCanvasStore.setState((s) => ({
        nodes: s.nodes.map((n) => ({ ...n, selected: n.id === nid })),
      }));
    });
    pulseHighlightNode(nid);
    requestViewportFocus({ nodeIds: [nid], highlight: true, ts: Date.now() });
  };

  if (!presence.mounted || typeof document === 'undefined') return null;

  const activeSrtCueText =
    selectedSubtitleNode && parsedSubtitleCues.length > 0
      ? (parsedSubtitleCues.find(
          (c) => globalElapsed >= c.startSec && globalElapsed <= c.endSec,
        )?.text ?? '')
      : selectedSubtitleNode
        ? ((selectedSubtitleNode.data.output?.text || selectedSubtitleNode.data.prompt || '')
            .split(/\r?\n/)
            .map((l) => l.trim())
            .filter(Boolean)[safeShotIdx] ?? '')
        : '';

  const currentSubtitle = selectedSubtitleNode
    ? activeSrtCueText
    : currentShot?.data.prompt?.trim() || currentShot?.data.title?.trim() || '';

  const busy = exporting || preparingPdf;

  return createPortal(
    <div
      role="dialog"
      aria-modal="true"
      aria-label="分镜连播预览与一键粗剪成片"
      style={{ zIndex: LAYERS.MODAL }}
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
          e.target === e.currentTarget && backdropPointerDownRef.current && !busy;
        backdropPointerDownRef.current = false;
        if (shouldClose) closeStoryboardPlayer();
      }}
      className={`fixed inset-0 flex items-center justify-center p-4 sm:p-6 transition-opacity duration-180 ease-[cubic-bezier(0.2,0.8,0.2,1)] ${
        presence.active
          ? 'bg-scrim opacity-100 backdrop-blur-[6px]'
          : 'pointer-events-none opacity-0'
      }`}
    >
      <div
        onClick={(e) => e.stopPropagation()}
        className={`flex max-h-[calc(100dvh-32px)] sm:max-h-[calc(100dvh-48px)] w-full max-w-[1080px] flex-col overflow-hidden rounded-[22px] border border-line-strong/80 bg-shell/96 text-fg shadow-lm-lg backdrop-blur-2xl transition-[opacity,transform] duration-200 ease-[cubic-bezier(0.2,0.8,0.2,1)] ${
          presence.active ? 'scale-100 opacity-100' : 'scale-[0.98] opacity-0'
        }`}
      >
        {/* Hidden synced soundtrack audio element */}
        {selectedAudioNode?.data.output?.url && (
          <audio
            ref={bgmAudioRef}
            src={selectedAudioNode.data.output.url}
            loop
            preload="auto"
            className="hidden"
          />
        )}

        {/* Header */}
        <header className="flex shrink-0 items-start justify-between gap-4 border-b border-line px-6 pt-5 pb-4">
          <div className="flex min-w-0 flex-1 items-start gap-3">
            <div className="mt-0.5 flex h-8 w-8 shrink-0 items-center justify-center rounded-[8px] border border-line bg-control text-accent">
              <Clapperboard className="h-4 w-4" />
            </div>
            <div className="min-w-0 flex-1">
              <div className="flex flex-wrap items-center gap-2">
                <h2 className="truncate text-[15px] leading-6 font-semibold text-fg">
                  分镜连播预览与一键粗剪导出
                </h2>
                <Badge className="tabular-nums">
                  共 {sequenceNodes.length} 镜 · 约 {formatDurationClock(totalDuration)}
                </Badge>
              </div>
              <p className="mt-1 truncate text-[12px] leading-relaxed text-fg-muted">
                已按画布连线拓扑与从左到右顺序自动编排镜头，可自由调序、挂载音轨字幕并导出 MP4 或图文分镜单
              </p>
            </div>
          </div>

          <IconButton
            disabled={exporting || preparingPdf}
            onClick={closeStoryboardPlayer}
            aria-label="关闭分镜粗剪台"
            className="-mt-0.5 -mr-1.5"
          >
            <X className="h-4 w-4" />
          </IconButton>
        </header>

        {/* Body */}
        <div className="grid min-h-0 flex-1 grid-cols-1 gap-5 overflow-y-auto p-5 sm:p-6 lg:grid-cols-[1fr_348px] lg:overflow-hidden">
          {/* Left: Sequential Video Stage + Segmented Timeline + Shot Strip */}
          <div className="flex min-h-0 min-w-0 flex-col gap-3 lg:overflow-y-auto">
            <div
              onClick={togglePlayPause}
              className="relative flex aspect-video max-h-[44dvh] w-full shrink-0 items-center justify-center overflow-hidden rounded-[12px] border border-line bg-[#0b0c0f] cursor-pointer [color-scheme:dark]"
            >
              {currentShot?.data.output?.url ? (
                <>
                  <video
                    key={currentShot.id}
                    ref={videoRef}
                    src={currentShot.data.output.url}
                    poster={currentShot.data.output.thumbnail_url || undefined}
                    playsInline
                    preload="auto"
                    muted={muteClipNativeAudio}
                    onPlay={() => setIsPlaying(true)}
                    onPause={() => setIsPlaying(false)}
                    onLoadedMetadata={(e) => {
                      const d = e.currentTarget.duration;
                      if (Number.isFinite(d) && d > 0) {
                        setMeasuredDurations((prev) =>
                          prev[currentShot.id] === d ? prev : { ...prev, [currentShot.id]: d },
                        );
                      }
                    }}
                    onTimeUpdate={(e) => {
                      const ct = e.currentTarget.currentTime || 0;
                      shotCurrentTimeRef.current = ct;
                      setShotCurrentTime(ct);
                    }}
                    onEnded={handleShotEnded}
                    className="h-full w-full object-contain select-none"
                  />

                  {/* Top-Left Shot Indicator Badge */}
                  <div className="pointer-events-none absolute top-3 left-3 flex items-center gap-1.5 rounded-[6px] border border-white/15 bg-[#0b0c0f]/80 px-2.5 py-1 text-[11px] font-medium text-white backdrop-blur-xs">
                    <span className="font-mono font-semibold text-accent tabular-nums">
                      SHOT {String(safeShotIdx + 1).padStart(2, '0')}/{String(sequenceNodes.length).padStart(2, '0')}
                    </span>
                    <span className="text-white/40">·</span>
                    <span className="max-w-[220px] truncate">{currentShot.data.title || '镜头'}</span>
                  </div>

                  {/* Optional Subtitle / Prompt Overlay */}
                  {showSubtitles && currentSubtitle && (
                    <div className="pointer-events-none absolute inset-x-6 bottom-4 flex justify-center">
                      <div className="max-w-[88%] rounded-[8px] border border-white/10 bg-[#0b0c0f]/80 px-3.5 py-1.5 text-center text-[12px] leading-relaxed text-white/95 shadow-lm-md backdrop-blur-xs line-clamp-2">
                        {currentSubtitle}
                      </div>
                    </div>
                  )}

                  {!isPlaying && (
                    <div className="pointer-events-none absolute inset-0 flex items-center justify-center bg-black/25">
                      <div className="flex h-12 w-12 items-center justify-center rounded-[12px] border border-white/20 bg-[#0b0c0f]/85 text-white shadow-lm-lg">
                        <Play className="ml-0.5 h-5 w-5 fill-current text-accent" />
                      </div>
                    </div>
                  )}
                </>
              ) : (
                <div className="flex flex-col items-center gap-2 text-white/50">
                  <Clapperboard className="h-8 w-8 opacity-60" />
                  <span className="text-[13px]">当前画布暂无可连播的视频镜头</span>
                </div>
              )}
            </div>

            {/* Segmented Shot Progress Timeline (--lm-accent) & Transport Controls */}
            <div className="rounded-[12px] border border-line bg-panel px-3.5 py-2.5">
              {/* Segmented Shot Progress Timeline in Warm-Amber --lm-accent */}
              {sequenceNodes.length > 0 ? (
                <div className="mb-2.5 flex h-2 w-full items-center gap-1">
                  {sequenceNodes.map((shot, idx) => {
                    const shotDur = Math.max(0.5, estimateClipDuration(shot, measuredDurations));
                    const segPct =
                      idx < safeShotIdx
                        ? 100
                        : idx > safeShotIdx
                          ? 0
                          : Math.min(100, Math.max(0, (shotCurrentTime / shotDur) * 100));
                    return (
                      <button
                        key={`seg_${shot.id}`}
                        type="button"
                        onClick={() => jumpToShot(idx, isPlaying)}
                        title={`跳转至镜头 #${String(idx + 1).padStart(2, '0')} · ${shot.data.title || '镜头'}`}
                        style={{ flexGrow: shotDur, flexBasis: 0 }}
                        className="relative h-2 overflow-hidden rounded-[4px] bg-control cursor-pointer"
                      >
                        <div
                          style={{
                            width: `${segPct}%`,
                            backgroundColor: 'var(--lm-accent)',
                          }}
                          className="h-full transition-[width] duration-120"
                        />
                      </button>
                    );
                  })}
                </div>
              ) : (
                <div className="mb-2.5 flex h-1.5 w-full overflow-hidden rounded-[4px] bg-control">
                  <div
                    style={{
                      width: `${globalProgressPct}%`,
                      backgroundColor: 'var(--lm-accent)',
                    }}
                    className="h-full transition-[width] duration-150"
                  />
                </div>
              )}

              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex items-center gap-1.5">
                  <IconButton
                    size="sm"
                    disabled={safeShotIdx <= 0}
                    onClick={() => jumpToShot(safeShotIdx - 1, true)}
                    title="上一镜 (←)"
                  >
                    <SkipBack className="h-4 w-4" />
                  </IconButton>

                  <Button
                    variant="primary"
                    size="sm"
                    disabled={!currentShot}
                    onClick={togglePlayPause}
                    title="播放 / 暂停 (Space)"
                    className="h-7 w-7 px-0"
                  >
                    {isPlaying ? (
                      <Pause className="h-3.5 w-3.5 fill-current" />
                    ) : (
                      <Play className="ml-0.5 h-3.5 w-3.5 fill-current" />
                    )}
                  </Button>

                  <IconButton
                    size="sm"
                    disabled={safeShotIdx >= sequenceNodes.length - 1}
                    onClick={() => jumpToShot(safeShotIdx + 1, true)}
                    title="下一镜 (→)"
                  >
                    <SkipForward className="h-4 w-4" />
                  </IconButton>

                  <span className="ml-1.5 font-mono text-[12px] text-fg-muted tabular-nums">
                    {formatDurationClock(globalElapsed)} / {formatDurationClock(totalDuration)}
                  </span>
                </div>

                <div className="flex items-center gap-1.5">
                  <Chip
                    active={loopPlayback}
                    onClick={() => setLoopPlayback((v) => !v)}
                    title="循环连播全部镜头"
                  >
                    <Repeat className="h-3 w-3" />
                    <span>循环</span>
                  </Chip>

                  <Chip
                    active={showSubtitles}
                    onClick={() => setShowSubtitles((v) => !v)}
                    title="显示 / 隐藏分镜提示词字幕"
                  >
                    <Captions className="h-3.5 w-3.5" />
                    <span>字幕</span>
                  </Chip>

                  <Chip
                    active={muteClipNativeAudio}
                    onClick={() => setMuteClipNativeAudio((v) => !v)}
                    title={
                      muteClipNativeAudio
                        ? '恢复原视频环境音'
                        : '静音原视频声音（仅听配音音轨）'
                    }
                  >
                    {muteClipNativeAudio ? (
                      <VolumeX className="h-3.5 w-3.5" />
                    ) : (
                      <Volume2 className="h-3.5 w-3.5" />
                    )}
                    <span>{muteClipNativeAudio ? '原音静音' : '原音开启'}</span>
                  </Chip>
                </div>
              </div>
            </div>

            {/* Shot Strip with Reorder & Add Shot */}
            <div className="rounded-[12px] border border-line bg-panel p-3">
              <div className="mb-2.5 flex items-center justify-between gap-2">
                <span className="text-[12px] font-semibold text-fg tabular-nums">
                  分镜序列轨道 ({sequenceNodes.length})
                </span>

                {remainingVideos.length > 0 && (
                  <div ref={addShotPickerRef} className="relative">
                    <Button
                      variant="secondary"
                      size="sm"
                      onClick={() => setAddShotPickerOpen((v) => !v)}
                      icon={<Plus className="h-3 w-3" />}
                      className="tabular-nums"
                    >
                      添加画布镜头 ({remainingVideos.length})
                    </Button>

                    {addShotPickerOpen && (
                      <div
                        style={{ zIndex: LAYERS.INLINE_POPOVER }}
                        className="lumen-anim-popover-up absolute right-0 bottom-full mb-1.5 max-h-48 w-60 space-y-1 overflow-y-auto rounded-[12px] border border-line-strong bg-elevated p-1.5 shadow-lm-lg"
                      >
                        {remainingVideos.map((vn) => (
                          <button
                            key={vn.id}
                            type="button"
                            onClick={() => handleAppendShot(vn.id)}
                            className="flex w-full items-center gap-2 rounded-[8px] px-2 py-1.5 text-left transition-colors hover:bg-hover cursor-pointer"
                          >
                            {vn.data.output?.thumbnail_url ? (
                              <img
                                src={vn.data.output.thumbnail_url}
                                alt={vn.data.title}
                                className="h-7 w-10 shrink-0 rounded-[5px] object-cover"
                              />
                            ) : (
                              <div className="flex h-7 w-10 shrink-0 items-center justify-center rounded-[5px] bg-control text-fg-muted">
                                <Clapperboard className="h-3 w-3" />
                              </div>
                            )}
                            <span className="truncate text-[12px] font-medium text-fg">
                              {vn.data.title || '视频镜头'}
                            </span>
                          </button>
                        ))}
                      </div>
                    )}
                  </div>
                )}
              </div>

              <div className="flex gap-2 overflow-x-auto pb-1">
                {sequenceNodes.map((shot, idx) => {
                  const isAct = idx === safeShotIdx;
                  const dur = estimateClipDuration(shot, measuredDurations);
                  const thumb = shot.data.output?.thumbnail_url || '';
                  return (
                    <div
                      key={shot.id}
                      onClick={() => jumpToShot(idx, true)}
                      className={`group/shot relative flex w-[152px] shrink-0 flex-col overflow-hidden rounded-[10px] border p-1.5 transition-colors cursor-pointer ${
                        isAct
                          ? 'border-accent bg-elevated shadow-lm-sm'
                          : 'border-line bg-control/45 hover:border-line-strong hover:bg-elevated'
                      }`}
                    >
                      <div className="relative mb-1.5 aspect-video w-full overflow-hidden rounded-[6px] bg-[#0b0c0f]">
                        {thumb ? (
                          <img
                            src={thumb}
                            alt={shot.data.title}
                            draggable={false}
                            className="h-full w-full object-cover select-none"
                          />
                        ) : (
                          <video
                            src={shot.data.output?.url}
                            muted
                            playsInline
                            preload="metadata"
                            className="h-full w-full object-cover select-none"
                          />
                        )}
                        <span className="absolute top-1 left-1 rounded-[4px] bg-[#0b0c0f]/80 px-1.5 py-0.5 font-mono text-[11px] font-semibold text-white tabular-nums">
                          #{String(idx + 1).padStart(2, '0')}
                        </span>
                        <span className="absolute right-1 bottom-1 rounded-[4px] bg-[#0b0c0f]/80 px-1.5 py-0.5 font-mono text-[11px] text-white tabular-nums">
                          {Math.round(dur)}s
                        </span>
                      </div>

                      <div className="flex items-center justify-between gap-1">
                        <span className="truncate text-[11px] font-medium text-fg">
                          {shot.data.title || `镜头 ${idx + 1}`}
                        </span>
                        <div
                          onClick={(e) => e.stopPropagation()}
                          className="flex shrink-0 items-center gap-0.5"
                        >
                          <button
                            type="button"
                            disabled={idx === 0}
                            onClick={() => handleMoveShot(idx, -1)}
                            title="前移镜头"
                            className="flex h-5 w-5 items-center justify-center rounded-[5px] text-fg-faint hover:bg-hover hover:text-fg disabled:opacity-25 cursor-pointer"
                          >
                            <ArrowUp className="h-3 w-3 -rotate-90" />
                          </button>
                          <button
                            type="button"
                            disabled={idx === sequenceNodes.length - 1}
                            onClick={() => handleMoveShot(idx, 1)}
                            title="后移镜头"
                            className="flex h-5 w-5 items-center justify-center rounded-[5px] text-fg-faint hover:bg-hover hover:text-fg disabled:opacity-25 cursor-pointer"
                          >
                            <ArrowDown className="h-3 w-3 -rotate-90" />
                          </button>
                          {sequenceNodes.length > 1 && (
                            <button
                              type="button"
                              onClick={() => handleRemoveShot(shot.id)}
                              title="移出本序列"
                              className="flex h-5 w-5 items-center justify-center rounded-[5px] text-fg-faint hover:bg-danger/12 hover:text-danger cursor-pointer"
                            >
                              <X className="h-3 w-3" />
                            </button>
                          )}
                        </div>
                      </div>
                    </div>
                  );
                })}
              </div>
            </div>
          </div>

          {/* Right: Audio Track + Subtitle Burn + Rough-Cut MP4 + Storyboard Sheet Export */}
          <div className="flex min-h-0 flex-col justify-between rounded-[12px] border border-line bg-panel p-5 lg:overflow-y-auto">
            <div className="space-y-3.5">
              {/* Optional Audio Soundtrack Selector */}
              <div className="space-y-1.5">
                <label className="flex items-center gap-1.5 text-[12px] font-semibold text-fg">
                  <Music className="h-3.5 w-3.5 text-fg-muted" />
                  <span>配音 / 背景音乐音轨</span>
                </label>
                <select
                  value={selectedAudioId}
                  onChange={(e) => {
                    const nextId = e.target.value;
                    setSelectedAudioId(nextId);
                    if (!nextId) {
                      bgmAudioRef.current?.pause();
                    }
                  }}
                  className="h-8 w-full rounded-[8px] border border-line bg-control px-2.5 text-[12px] text-fg outline-none focus:border-accent"
                >
                  <option value="">不使用外挂音轨（保留各镜头原声）</option>
                  {audioNodes.map((an) => (
                    <option key={an.id} value={an.id}>
                      {an.data.title || '音频节点'}
                    </option>
                  ))}
                </select>
              </div>

              {/* Optional Subtitle Burn Selector */}
              <div className="space-y-1.5">
                <label className="flex items-center gap-1.5 text-[12px] font-semibold text-fg">
                  <Captions className="h-3.5 w-3.5 text-fg-muted" />
                  <span>烧录台词字幕（可选）</span>
                </label>
                <select
                  value={selectedSubtitleId}
                  onChange={(e) => setSelectedSubtitleId(e.target.value)}
                  className="h-8 w-full rounded-[8px] border border-line bg-control px-2.5 text-[12px] text-fg outline-none focus:border-accent"
                >
                  <option value="">不烧录外挂字幕</option>
                  {subtitleTextNodes.map((tn) => {
                    const subLike = isSubtitleLikeTextNode(tn);
                    return (
                      <option key={tn.id} value={tn.id}>
                        {subLike ? `[字幕] ${tn.data.title}` : tn.data.title}
                      </option>
                    );
                  })}
                </select>
              </div>

              <div className="h-px bg-line" />

              {/* One-Click Rough-Cut MP4 Export */}
              <div className="space-y-2.5">
                <div className="text-[13px] font-semibold text-fg">导出粗剪成片 MP4</div>

                <SegmentedControl
                  size="sm"
                  fullWidth
                  value={exportResolution}
                  onChange={setExportResolution}
                  options={[
                    { value: '720p', label: '720P' },
                    { value: '1080p', label: '1080P' },
                  ]}
                />

                <label className="block space-y-1">
                  <span className="text-[11px] text-fg-muted">成片标题</span>
                  <Input
                    type="text"
                    value={exportTitle}
                    onChange={(e) => setExportTitle(e.target.value)}
                    placeholder={`${canvasTitle || '分镜'} · 粗剪成片`}
                  />
                </label>

                <div
                  className={`flex items-center justify-between gap-2 rounded-[8px] border border-line bg-elevated px-3 py-2 ${
                    canEditActiveCanvas ? '' : 'opacity-55'
                  }`}
                >
                  <span className="text-[12px] font-medium text-fg">
                    同时生成为画布视频节点
                  </span>
                  <Switch
                    size="sm"
                    disabled={!canEditActiveCanvas}
                    checked={canEditActiveCanvas ? saveToCanvas : false}
                    onChange={setSaveToCanvas}
                    ariaLabel="同时生成为画布视频节点"
                  />
                </div>

                <Button
                  variant="primary"
                  loading={exporting}
                  disabled={!isAuthenticated || sequenceNodes.length === 0 || !activeCanvasId}
                  onClick={() => void handleExportRoughCut()}
                  icon={<Clapperboard className="h-4 w-4" />}
                  className="w-full"
                >
                  {!isAuthenticated
                    ? '请登录后合成导出 MP4'
                    : exporting
                      ? '正在合成粗剪 MP4...'
                      : '一键合成导出 MP4'}
                </Button>

                {exportError && (
                  <div className="rounded-[8px] border border-danger/30 bg-danger/10 px-3 py-2 text-[12px] text-danger">
                    {exportError}
                  </div>
                )}

                {exportResult && (
                  <div className="space-y-2 rounded-[12px] border border-ok/30 bg-ok/10 p-3">
                    <div className="flex items-center gap-1.5 text-[12px] font-semibold text-ok">
                      <CheckCircle2 className="h-3.5 w-3.5 shrink-0" />
                      <span>粗剪成片已就绪</span>
                    </div>
                    <div className="text-[11px] text-fg-muted tabular-nums">
                      共 {exportResult.clip_count} 镜 · {exportResult.duration_seconds.toFixed(1)}s
                      {exportResult.size_bytes > 0
                        ? ` · ${formatBytesSize(exportResult.size_bytes)}`
                        : ''}
                    </div>
                    <div className="flex flex-wrap items-center gap-1.5 pt-0.5">
                      <a
                        href={exportResult.url}
                        download={`${(exportTitle.trim() || '粗剪成片').replace(/[\\/:*?"<>|]/g, '_')}.mp4`}
                        target="_blank"
                        rel="noreferrer"
                        className="lm-press inline-flex h-7 flex-1 items-center justify-center gap-1.5 rounded-full bg-cta px-3 text-[12px] font-medium text-cta-fg shadow-lm-cta transition-colors hover:bg-cta-hover"
                      >
                        <Download className="h-3.5 w-3.5" />
                        <span>下载 MP4 成片</span>
                      </a>
                      {exportResult.node_id && (
                        <Button
                          variant="secondary"
                          size="sm"
                          onClick={handleLocateExportedNode}
                          icon={<Crosshair className="h-3 w-3" />}
                        >
                          定位节点
                        </Button>
                      )}
                    </div>
                  </div>
                )}
              </div>

              <div className="h-px bg-line" />

              {/* Storyboard Sheet Export (Markdown + Printable PDF View — works in Read-Only mode too!) */}
              <div className="space-y-2">
                <div className="flex items-center justify-between">
                  <span className="text-[13px] font-semibold text-fg">导出图文分镜单</span>
                  <span className="text-[11px] text-fg-faint">支持审片与提案交付</span>
                </div>

                <div className="grid grid-cols-1 gap-1.5">
                  <Button
                    variant="secondary"
                    size="sm"
                    disabled={sequenceNodes.length === 0}
                    onClick={handleDownloadMarkdownSheet}
                    icon={<FileText className="h-3.5 w-3.5" />}
                    className="w-full"
                  >
                    下载 Markdown 分镜稿
                  </Button>

                  <Button
                    variant="secondary"
                    size="sm"
                    loading={preparingPdf}
                    disabled={sequenceNodes.length === 0}
                    onClick={() => void handlePrintPdfStoryboardSheet()}
                    icon={<Printer className="h-3.5 w-3.5" />}
                    className="w-full"
                  >
                    {preparingPdf ? '正在提取画面生成分镜表...' : '打印 / 存为 PDF 分镜表'}
                  </Button>
                </div>
              </div>
            </div>

            <div className="mt-3.5 border-t border-line pt-2.5 text-[11px] leading-relaxed text-fg-faint">
              快捷键：空格播放/暂停，← / → 切换上下镜头，Esc 关闭预览窗。
            </div>
          </div>
        </div>
      </div>
    </div>,
    document.body,
  );
}
