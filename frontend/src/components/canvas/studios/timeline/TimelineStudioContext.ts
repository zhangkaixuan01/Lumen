import { createContext, useContext } from 'react';
import type { LumenMediaNode } from '@/types/canvas';
import type { ActionResult } from './timelineActions';
import type { TimelineStateApi } from './useTimelineState';
import type { TimelinePlaybackApi } from './useTimelinePlayback';
import type {
  SfxCatalogItem,
  MediaAnchors,
  MediaRefStatus,
  TimelineAnchorMarker,
  TimelineMediaInfo,
  TimelineSpec,
} from './types';

export interface TimelineStudioContextValue {
  canvasId: string | null;
  /** Can persist drafts / update canvas nodes */
  canEdit: boolean;
  isAuthenticated: boolean;
  state: TimelineStateApi;
  playback: TimelinePlaybackApi;
  resolveMedia: (nodeId: string) => TimelineMediaInfo | null;
  requestAlignment: (clipKey?: string) => void;
  mediaStatus: Record<string, MediaRefStatus>;
  markers: TimelineAnchorMarker[];
  anchorsByNode: Record<string, MediaAnchors | undefined>;
  videoNodes: LumenMediaNode[];
  audioNodes: LumenMediaNode[];
  textNodes: LumenMediaNode[];
  timelineTitle: string;
  setTimelineTitle: (t: string) => void;
  /** Apply a pure edit; commits, applies selection, toasts errors. Returns success. */
  runAction: (fn: (spec: TimelineSpec) => ActionResult, opts?: { coalesceKey?: string }) => boolean;
  notify: (text: string, kind?: 'info' | 'success' | 'warning') => void;
  /** Pixels-per-second shared between tracks & helpers */
  previewRatio: string;
  /** True when a nested confirmation modal (e.g. unsaved close prompt) blocks studio hotkeys */
  hotkeysBlocked?: boolean;
}

export const TimelineStudioContext = createContext<TimelineStudioContextValue | null>(null);

export function useTimelineStudio(): TimelineStudioContextValue {
  const ctx = useContext(TimelineStudioContext);
  if (!ctx) throw new Error('TimelineStudioContext missing');
  return ctx;
}

/** MIME type used for drag & drop from the media bin to tracks. */
export const TIMELINE_DND_MIME = 'application/x-lumen-timeline-item';

export type TimelineDragPayload =
  | { kind: 'canvas_video'; nodeId: string }
  | { kind: 'canvas_audio'; nodeId: string; role: 'voice' | 'music' | 'sfx' | 'unknown' }
  | { kind: 'text_node'; nodeId: string }
  | { kind: 'builtin_sfx'; item: SfxCatalogItem };
