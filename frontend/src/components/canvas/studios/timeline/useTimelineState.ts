/**
 * Timeline Studio editing state: immutable 50-step undo/redo, selection, track M/S, revision tracking,
 * 3s idle autosave (PUT / POST timeline-draft), 409 conflict + remote (Agent) update detection.
 */
import { useCallback, useEffect, useLayoutEffect, useMemo, useReducer, useRef, useState } from 'react';
import {
  createTimelineDraftApi,
  fetchTimelineSnapshotApi,
  isTimelineConflictError,
  saveTimelineDraftApi,
} from '@/api/timeline';
import type { TimelinePlaybackApi } from './useTimelinePlayback';
import { timelineDraftJobs } from './useTimelineJobPolling';
import { runWithoutTemporalHistory, useCanvasStore } from '@/store/useCanvasStore';
import {
  coerceTimelineSpec,
  computeTimelineLayout,
  createEmptySpec,
  normalizeSpecClient,
  finalizeSpec,
} from './timelineMath';
import {
  DEFAULT_TRACK_MIX,
  type TimelineLayout,
  type TimelineSelection,
  type TimelineSpec,
  type TrackMixMap,
} from './types';

const HISTORY_LIMIT = 50;
const AUTOSAVE_IDLE_MS = 3000;
const COALESCE_MS = 1200;

// Local editing context belongs to the undo stack, never to the persisted TimelineSpec.
interface EditFocus {
  time: number;
  selection: TimelineSelection;
}

interface HistoryEntry {
  spec: TimelineSpec;
  focus: EditFocus;
}

interface HistoryState {
  present: TimelineSpec;
  past: HistoryEntry[];
  future: HistoryEntry[];
  restore: EditFocus | null;
  /** increments on every content change (commit / undo / redo / reset) */
  seq: number;
  /** seq value that is known to be persisted on the server */
  savedSeq: number;
  coalesceKey: string | null;
  coalesceAt: number;
}

type HistoryAction =
  | {
      type: 'commit';
      focus: EditFocus;
      restore: EditFocus | null;
      updater: (s: TimelineSpec) => TimelineSpec;
      key: string | null;
      now: number;
    }
  | { type: 'backfill'; updater: (s: TimelineSpec) => TimelineSpec }
  | { type: 'undo'; focus: EditFocus }
  | { type: 'redo'; focus: EditFocus }
  | { type: 'reset'; spec: TimelineSpec; previousFocus: EditFocus | null; clean: boolean }
  | { type: 'markSaved'; seq: number };

function specContentKey(s: TimelineSpec): string {
  const canonical = finalizeSpec(coerceTimelineSpec(s) ?? s);
  return JSON.stringify({ ...canonical, revision: 0 });
}

function historyReducer(state: HistoryState, action: HistoryAction): HistoryState {
  switch (action.type) {
    case 'commit': {
      const raw = action.updater(state.present);
      if (raw === state.present) return state;
      const next = finalizeSpec(raw);
      const coalesce =
        action.key !== null &&
        state.coalesceKey === action.key &&
        action.now - state.coalesceAt < COALESCE_MS &&
        state.past.length > 0;
      const past = coalesce
        ? state.past
        : [...state.past, { spec: state.present, focus: action.focus }].slice(-HISTORY_LIMIT);
      return {
        ...state,
        present: next,
        restore: action.restore,
        past,
        future: [],
        seq: state.seq + 1,
        coalesceKey: action.key,
        coalesceAt: action.now,
      };
    }
    case 'backfill': {
      const raw = action.updater(state.present);
      if (raw === state.present) return state;
      const next = finalizeSpec(raw);
      const wasClean = state.seq === state.savedSeq;
      const nextSeq = wasClean ? state.seq : state.seq + 1;
      return {
        ...state,
        present: next,
        seq: nextSeq,
        savedSeq: wasClean ? nextSeq : state.savedSeq,
      };
    }
    case 'undo': {
      if (state.past.length === 0) return state;
      const prev = state.past[state.past.length - 1];
      return {
        ...state,
        present: prev.spec,
        restore: prev.focus,
        past: state.past.slice(0, -1),
        future: [{ spec: state.present, focus: action.focus }, ...state.future].slice(0, HISTORY_LIMIT),
        seq: state.seq + 1,
        coalesceKey: null,
      };
    }
    case 'redo': {
      if (state.future.length === 0) return state;
      const [next, ...rest] = state.future;
      return {
        ...state,
        present: next.spec,
        restore: next.focus,
        past: [...state.past, { spec: state.present, focus: action.focus }].slice(-HISTORY_LIMIT),
        future: rest,
        seq: state.seq + 1,
        coalesceKey: null,
      };
    }
    case 'reset': {
      const seq = state.seq + 1;
      return {
        present: action.spec,
        restore: null,
        past: action.previousFocus
          ? [...state.past, { spec: state.present, focus: action.previousFocus }].slice(-HISTORY_LIMIT)
          : [],
        future: [],
        seq,
        savedSeq: action.clean ? seq : state.savedSeq,
        coalesceKey: null,
        coalesceAt: 0,
      };
    }
    case 'markSaved':
      return { ...state, savedSeq: action.seq };
    default:
      return state;
  }
}

export type TimelineSaveState = 'idle' | 'saving' | 'saved' | 'error' | 'conflict';

export interface RemoteUpdateInfo {
  revision: number;
  spec: TimelineSpec;
}

export interface UseTimelineStateArgs {
  canvasId: string | null;
  canEdit: boolean;
  /** Title used when saving/creating a timeline draft node */
  draftTitle: string;
  onTitleSynced?: (title: string) => void;
  serverTitle?: string;
  /** Suppresses idle POST /timeline-draft auto-creation (e.g. when saveMode === 'export_only' or new_node render is active) */
  suppressAutoCreateDraft?: boolean;
  /** Raw `config.timeline_spec` of the bound node from the canvas store (for remote update detection) */
  serverSpecRaw: Record<string, unknown> | null | undefined;
  /** Expected revision (`submittedRevision + 1`) from an in-flight `update_node` render on this node */
  expectedRenderRevision?: number | null;
  /** Submitted spec corresponding to `expectedRenderRevision` */
  expectedRenderSpec?: TimelineSpec | null;
  onNodeCreated?: (nodeId: string) => void;
}

export function useTimelineState({
  canvasId,
  canEdit,
  draftTitle,
  onTitleSynced,
  serverTitle,
  suppressAutoCreateDraft = false,
  serverSpecRaw,
  expectedRenderRevision = null,
  expectedRenderSpec = null,
  onNodeCreated,
}: UseTimelineStateArgs) {
  const [hist, dispatch] = useReducer(historyReducer, undefined, () => ({
    present: createEmptySpec(),
    restore: null,
    past: [],
    future: [],
    seq: 0,
    savedSeq: 0,
    coalesceKey: null,
    coalesceAt: 0,
  }));
  const [loaded, setLoaded] = useState(false);
  const [nodeId, setNodeIdState] = useState<string | null>(null);
  const [baseRevision, setBaseRevisionState] = useState(0);
  const [savedTitle, setSavedTitleState] = useState('');
  const [saveState, setSaveState] = useState<TimelineSaveState>('idle');
  const [saveError, setSaveError] = useState<string | null>(null);
  const [conflictRevision, setConflictRevision] = useState<number | null>(null);
  const [remoteUpdate, setRemoteUpdate] = useState<RemoteUpdateInfo | null>(null);
  const [selection, setSelection] = useState<TimelineSelection>(null);
  const [trackMix, setTrackMix] = useState<TrackMixMap>(DEFAULT_TRACK_MIX);

  const playbackRef = useRef<Pick<TimelinePlaybackApi, 'getTime' | 'pause' | 'seek'> | null>(null);
  const selectionRef = useRef(selection);
  selectionRef.current = selection;
  const currentFocus = useCallback((): EditFocus => ({
    time: playbackRef.current?.getTime() ?? 0,
    selection: selectionRef.current,
  }), []);

  // Seek only after playback sees the restored layout. Seeking before it could
  // incorrectly clamp the old cursor to the end of a shorter replacement.
  useLayoutEffect(() => {
    if (!hist.restore) return;
    setSelection(hist.restore.selection);
    playbackRef.current?.pause();
    playbackRef.current?.seek(hist.restore.time);
  }, [hist.restore]);

  const spec = hist.present;
  const normalizedDraftTitle = draftTitle.trim();
  const titleDirty =
    Boolean(nodeId) && normalizedDraftTitle.length > 0 && normalizedDraftTitle !== savedTitle;
  const dirty = hist.seq !== hist.savedSeq || titleDirty;
  const layout: TimelineLayout = useMemo(() => computeTimelineLayout(spec), [spec]);

  // Refs for async callbacks & session isolation
  const specRef = useRef(spec);
  specRef.current = spec;
  const seqRef = useRef(hist.seq);
  seqRef.current = hist.seq;
  const dirtyRef = useRef(dirty);
  dirtyRef.current = dirty;
  const loadedRef = useRef(false);
  const sessionEpochRef = useRef(0);
  const draftJobs = useRef<ReturnType<typeof timelineDraftJobs> | null>(null);
  const createOperation = useRef<string | undefined>(undefined);
  const loadedCanvasIdRef = useRef<string | null>(null);
  const retryTimerRef = useRef<number | null>(null);
  const inflightSavePromiseRef = useRef<Promise<boolean> | null>(null);
  const inflightSaveTokenRef = useRef(0);
  const inflightSaveKeyRef = useRef('');
  const nodeIdRef = useRef<string | null>(null);
  const baseRevisionRef = useRef(0);
  const savedTitleRef = useRef('');
  const conflictTitle = useRef<string | undefined>(undefined);
  const savingRef = useRef(false);
  const pendingSaveRef = useRef(false);
  const canvasIdRef = useRef(canvasId);
  canvasIdRef.current = canvasId;
  const draftTitleRef = useRef(draftTitle);
  draftTitleRef.current = draftTitle;
  const titleSyncRef = useRef(onTitleSynced);
  titleSyncRef.current = onTitleSynced;
  const onNodeCreatedRef = useRef(onNodeCreated);
  onNodeCreatedRef.current = onNodeCreated;
  const saveStateRef = useRef(saveState);
  saveStateRef.current = saveState;
  const expectedRenderRevRef = useRef<number | null>(expectedRenderRevision);
  expectedRenderRevRef.current = expectedRenderRevision;
  const expectedRenderSpecRef = useRef<TimelineSpec | null>(expectedRenderSpec);
  expectedRenderSpecRef.current = expectedRenderSpec;

  const clearRetryTimer = useCallback(() => {
    if (retryTimerRef.current !== null) {
      window.clearTimeout(retryTimerRef.current);
      retryTimerRef.current = null;
    }
  }, []);

  useEffect(() => {
    return () => {
      clearRetryTimer();
    };
  }, [clearRetryTimer]);

  const setNodeId = useCallback((id: string | null) => {
    if (id && draftJobs.current) {
      draftJobs.current.bind(id);
      draftJobs.current = null;
    }
    nodeIdRef.current = id;
    setNodeIdState(id);
  }, []);
  const setBaseRevision = useCallback((rev: number) => {
    baseRevisionRef.current = rev;
    setBaseRevisionState(rev);
  }, []);
  const setSavedTitle = useCallback((t: string) => {
    savedTitleRef.current = t;
    setSavedTitleState(t);
  }, []);

  /** Load a spec as the clean baseline (initial open). */
  const load = useCallback(
    (next: TimelineSpec, opts: { nodeId: string | null; markClean?: boolean; title?: string }) => {
      clearRetryTimer();
      sessionEpochRef.current += 1;
      draftJobs.current = !opts.nodeId && canvasIdRef.current ? timelineDraftJobs(canvasIdRef.current) : null;
      createOperation.current = undefined;
      loadedRef.current = true;
      loadedCanvasIdRef.current = canvasIdRef.current;
      savingRef.current = false;
      pendingSaveRef.current = false;
      inflightSavePromiseRef.current = null;
      inflightSaveKeyRef.current = '';

      const finalized = finalizeSpec(next);
      setNodeId(opts.nodeId);
      setBaseRevision(opts.nodeId ? Math.max(0, next.revision || 0) : 0);
      conflictTitle.current = undefined;
      setSavedTitle((opts.title ?? draftTitleRef.current).trim());
      dispatch({
        type: 'reset',
        spec: finalized,
        previousFocus: null,
        clean: opts.markClean !== false,
      });
      saveStateRef.current = 'idle';
      setSaveState('idle');
      setSaveError(null);
      setConflictRevision(null);
      setRemoteUpdate(null);
      setSelection(null);
      setTrackMix(DEFAULT_TRACK_MIX);
      setLoaded(true);
    },
    [clearRetryTimer, setBaseRevision, setNodeId, setSavedTitle],
  );

  const unload = useCallback(() => {
    clearRetryTimer();
    sessionEpochRef.current += 1;
    draftJobs.current = null;
    loadedRef.current = false;
    loadedCanvasIdRef.current = null;
    savingRef.current = false;
    pendingSaveRef.current = false;
    inflightSavePromiseRef.current = null;
    inflightSaveKeyRef.current = '';

    setLoaded(false);
    setNodeId(null);
    setBaseRevision(0);
    setSavedTitle('');
    saveStateRef.current = 'idle';
    setSaveState('idle');
    setSaveError(null);
    setConflictRevision(null);
    setRemoteUpdate(null);
    setSelection(null);
  }, [clearRetryTimer, setBaseRevision, setNodeId, setSavedTitle]);

  /** Bind a newly rendered node (new_node or target_deleted_fallback) into this editing session. */
  const adoptRenderedNode = useCallback(
    (adoptedId: string, revision: number, opts?: { markClean?: boolean; title?: string }) => {
      if (!adoptedId || !loadedRef.current) return;
      setNodeId(adoptedId);
      setBaseRevision(Math.max(0, revision));
      setConflictRevision(null);
      setRemoteUpdate(null);
      if (opts?.markClean) {
        setSavedTitle((opts.title ?? draftTitleRef.current).trim());
        dispatch({ type: 'markSaved', seq: seqRef.current });
        saveStateRef.current = 'saved';
        setSaveState('saved');
        setSaveError(null);
      }
    },
    [setBaseRevision, setNodeId, setSavedTitle],
  );

  /** Advance baseRevision when our own update_node render job bumped the node's spec revision cleanly. */
  const advanceRevisionFromRender = useCallback(
    (targetNodeId: string, expectedBaseRev: number, nextRev: number) => {
      if (!loadedRef.current) return;
      if (nodeIdRef.current !== targetNodeId) return;
      if (baseRevisionRef.current !== expectedBaseRev) return;
      if (nextRev <= expectedBaseRev) return;
      setBaseRevision(nextRev);
      setRemoteUpdate((prev) => (prev && prev.revision <= nextRev ? null : prev));
    },
    [setBaseRevision],
  );

  const commit = useCallback(
    (
      updater: (s: TimelineSpec) => TimelineSpec,
      opts?: { coalesceKey?: string; select?: TimelineSelection; pauseAt?: number },
    ) => {
      const focus = currentFocus();
      const selection = opts?.select === undefined ? focus.selection : opts.select;
      dispatch({
        type: 'commit',
        focus,
        restore: opts?.pauseAt === undefined ? null : { time: opts.pauseAt, selection },
        updater,
        key: opts?.coalesceKey ?? null,
        now: Date.now(),
      });
      if (opts?.select !== undefined && opts.pauseAt === undefined) setSelection(opts.select);
    },
    [currentFocus],
  );

  const backfillDurations = useCallback((updater: (s: TimelineSpec) => TimelineSpec) => {
    dispatch({ type: 'backfill', updater });
  }, []);

  const undo = useCallback(() => dispatch({ type: 'undo', focus: currentFocus() }), [currentFocus]);
  const redo = useCallback(() => dispatch({ type: 'redo', focus: currentFocus() }), [currentFocus]);

  const getEditKey = useCallback(() => `${seqRef.current}:${draftTitleRef.current.trim()}`, []);
  const saveNow = useCallback(async (): Promise<boolean> => {
    const readSaveState = (): TimelineSaveState => saveStateRef.current;
    const cid = canvasIdRef.current;
    const epoch = sessionEpochRef.current;
    if (!loadedRef.current || !cid || loadedCanvasIdRef.current !== cid || !canEdit) {
      return false;
    }
    if (readSaveState() === 'conflict') return false;

    if (savingRef.current && inflightSavePromiseRef.current) {
      const currentKey = getEditKey();
      if (inflightSaveKeyRef.current === currentKey) {
        return inflightSavePromiseRef.current;
      }
      pendingSaveRef.current = true;
      const firstOk = await inflightSavePromiseRef.current;
      if (
        !firstOk ||
        !loadedRef.current ||
        epoch !== sessionEpochRef.current ||
        loadedCanvasIdRef.current !== cid ||
        canvasIdRef.current !== cid ||
        readSaveState() === 'conflict'
      ) {
        return false;
      }
      if (!dirtyRef.current) return true;
      clearRetryTimer();
      // Several callers can be waiting on the same save. Recheck the in-flight
      // key after awaiting so only the first waiter submits the next revision.
      return saveNowRef.current();
    } else if (savingRef.current) {
      pendingSaveRef.current = true;
      return false;
    }

    const current = specRef.current;
    if (current.video_clips.length === 0) return false;
    clearRetryTimer();
    const seqAtStart = seqRef.current;
    const trimmedTitle = draftTitleRef.current.trim();
    const base = baseRevisionRef.current;
    const payload: TimelineSpec = { ...normalizeSpecClient(current), revision: base };
    const saveToken = ++inflightSaveTokenRef.current;
    savingRef.current = true;
    inflightSaveKeyRef.current = `${seqAtStart}:${trimmedTitle}`;
    let savedSuccessfully = false;
    saveStateRef.current = 'saving';
    setSaveState('saving');
    setSaveError(null);

    const runPromise = (async (): Promise<boolean> => {
      try {
        const targetId = nodeIdRef.current;
        if (!targetId && !createOperation.current) {
          const bytes = crypto.getRandomValues(new Uint8Array(16));
          createOperation.current = Array.from(bytes, b => b.toString(16).padStart(2, '0')).join('');
        }
        const res = targetId
          ? await saveTimelineDraftApi(cid, targetId, {
              timeline_spec: payload,
              expected_revision: base,
              ...(trimmedTitle && trimmedTitle !== savedTitleRef.current
                ? { title: trimmedTitle, expected_title: savedTitleRef.current }
                : {}),
            })
          : await createTimelineDraftApi(cid, {
              operation_id: createOperation.current,
              timeline_spec: payload,
              title: trimmedTitle || '成片工程',
            });
        if (
          !loadedRef.current ||
          epoch !== sessionEpochRef.current ||
          canvasIdRef.current !== cid ||
          loadedCanvasIdRef.current !== cid
        ) {
          return false;
        }
        const rev = typeof res.revision === 'number' ? res.revision : base + 1;
        setBaseRevision(rev);
        const createdId = res.node && typeof res.node.id === 'string' ? res.node.id : null;
        if (!targetId && createdId) {
          setNodeId(createdId);
          onNodeCreatedRef.current?.(createdId);
        }
        if (
          res.node &&
          typeof res.node === 'object' &&
          useCanvasStore.getState().activeCanvasId === cid
        ) {
          useCanvasStore.getState().upsertServerNodesAndEdges([res.node], []);
        }
        const saved = typeof res.node?.title === 'string' ? res.node.title.trim() : trimmedTitle;
        setSavedTitle(saved);
        if (draftTitleRef.current.trim() === trimmedTitle && saved !== trimmedTitle) {
          titleSyncRef.current?.(saved);
        }
        dispatch({ type: 'markSaved', seq: seqAtStart });
        saveStateRef.current = 'saved';
        setSaveState('saved');
        savedSuccessfully = true;
        return true;
      } catch (err) {
        if (
          !loadedRef.current ||
          epoch !== sessionEpochRef.current ||
          canvasIdRef.current !== cid ||
          loadedCanvasIdRef.current !== cid
        ) {
          return false;
        }
        if (isTimelineConflictError(err)) {
          if (!nodeIdRef.current && err.draftNodeId) {
            setNodeId(err.draftNodeId);
            onNodeCreatedRef.current?.(err.draftNodeId);
          }
          saveStateRef.current = 'conflict';
          conflictTitle.current = err.currentTitle;
          setConflictRevision(err.currentRevision);
          setSaveState('conflict');
          setSaveError(err.message);
        } else {
          saveStateRef.current = 'error';
          setSaveState('error');
          setSaveError(err instanceof Error ? err.message : '保存失败');
        }
        return false;
      } finally {
        const ownsSave =
          inflightSaveTokenRef.current === saveToken && epoch === sessionEpochRef.current;
        if (ownsSave) {
          inflightSavePromiseRef.current = null;
          savingRef.current = false;
        }
        if (ownsSave && pendingSaveRef.current) {
          pendingSaveRef.current = false;
          if (
            loadedRef.current &&
            epoch === sessionEpochRef.current &&
            loadedCanvasIdRef.current === cid &&
            dirtyRef.current &&
            savedSuccessfully
          ) {
            clearRetryTimer();
            retryTimerRef.current = window.setTimeout(() => {
              retryTimerRef.current = null;
              if (
                loadedRef.current &&
                epoch === sessionEpochRef.current &&
                loadedCanvasIdRef.current === cid
              ) {
                void saveNowRef.current();
              }
            }, 400);
          }
        }
      }
    })();

    inflightSavePromiseRef.current = runPromise;
    return runPromise;
  }, [canEdit, clearRetryTimer, getEditKey, setBaseRevision, setNodeId, setSavedTitle]);
  const saveNowRef = useRef(saveNow);
  saveNowRef.current = saveNow;

  // 3s idle autosave
  useEffect(() => {
    if (!loaded || !dirty || !canEdit || !canvasId) return;
    if (!nodeId && suppressAutoCreateDraft) return;
    // A response may be lost after a successful POST. Do not keep creating
    // duplicate drafts every three seconds. Leave the dirty editor and retry action visible.
    if (saveState === 'conflict' || saveState === 'saving' || saveState === 'error') return;
    if (spec.video_clips.length === 0) return;
    const timer = window.setTimeout(() => void saveNowRef.current(), AUTOSAVE_IDLE_MS);
    return () => window.clearTimeout(timer);
  }, [
    loaded,
    dirty,
    canEdit,
    canvasId,
    nodeId,
    suppressAutoCreateDraft,
    saveState,
    hist.seq,
    normalizedDraftTitle,
    spec.video_clips.length,
  ]);

  useEffect(() => {
    if (!loaded || !nodeId || !serverTitle || saveState === 'saving' || saveState === 'conflict')
      return;
    const incoming = serverTitle.trim();
    if (
      incoming &&
      incoming !== savedTitleRef.current &&
      draftTitleRef.current.trim() === savedTitleRef.current
    ) {
      setSavedTitle(incoming);
      titleSyncRef.current?.(incoming);
    }
  }, [loaded, nodeId, serverTitle, saveState, setSavedTitle]);

  // Remote (Agent / collaborator) update detection via canvas store `config.timeline_spec`
  useEffect(() => {
    if (!loaded || !nodeId || !serverSpecRaw) return;
    if (saveState === 'saving') return;
    const remote = coerceTimelineSpec(serverSpecRaw);
    if (!remote) return;
    const rev = remote.revision || 0;
    if (rev <= baseRevisionRef.current) {
      if (remoteUpdate && remoteUpdate.revision <= baseRevisionRef.current) setRemoteUpdate(null);
      return;
    }
    const finalizedRemote = finalizeSpec(remote);
    const remoteContentKey = specContentKey(finalizedRemote);
    if (!dirtyRef.current && saveState !== 'conflict') {
      if (remoteContentKey === specContentKey(specRef.current)) {
        setBaseRevision(rev);
        setRemoteUpdate(null);
        return;
      }
      setBaseRevision(rev);
      dispatch({ type: 'reset', spec: finalizedRemote, previousFocus: currentFocus(), clean: true });
      setRemoteUpdate(null);
      return;
    }
    if (
      saveState !== 'conflict' &&
      expectedRenderRevRef.current != null &&
      rev === expectedRenderRevRef.current &&
      (expectedRenderSpecRef.current
        ? remoteContentKey === specContentKey(expectedRenderSpecRef.current)
        : remoteContentKey === specContentKey(specRef.current))
    ) {
      setBaseRevision(rev);
      setRemoteUpdate(null);
      return;
    }
    setRemoteUpdate({ revision: rev, spec: remote });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [serverSpecRaw, loaded, nodeId, saveState]);

  /** Accept the remote version (local unsaved changes stay undoable). */
  const syncRemote = useCallback(() => {
    const ru = remoteUpdate;
    if (!ru) return;
    setBaseRevision(ru.revision);
    dispatch({ type: 'reset', spec: finalizeSpec(ru.spec), previousFocus: currentFocus(), clean: true });
    setRemoteUpdate(null);
    setConflictRevision(null);
    saveStateRef.current = 'idle';
    setSaveState('idle');
    setSaveError(null);
  }, [currentFocus, remoteUpdate, setBaseRevision]);

  /** Resolve a 409: reload authoritative server version, or overwrite it with the local spec. */
  const resolveConflict = useCallback(
    async (mode: 'reload' | 'overwrite') => {
      const cid = canvasIdRef.current;
      const targetId = nodeIdRef.current;
      const epoch = sessionEpochRef.current;
      if (mode === 'overwrite' && conflictTitle.current !== undefined) {
        // Compare against the conflict the editor saw, never a subsequent unseen rename.
        savedTitleRef.current = conflictTitle.current.trim();
        conflictTitle.current = undefined;
      }
      if (mode === 'reload') {
        if (cid && targetId) {
          try {
            const snap = await fetchTimelineSnapshotApi(cid, targetId);
            if (
              !loadedRef.current ||
              epoch !== sessionEpochRef.current ||
              canvasIdRef.current !== cid ||
              nodeIdRef.current !== targetId
            ) {
              return;
            }
            const authoritative = coerceTimelineSpec(snap.timeline_spec);
            if (authoritative) {
              if (typeof snap.title === 'string') {
                setSavedTitle(snap.title.trim());
                titleSyncRef.current?.(snap.title);
              }
              runWithoutTemporalHistory(() => {
                if (useCanvasStore.getState().activeCanvasId === cid) {
                  void useCanvasStore.getState().updateNodeData(
                    targetId,
                    {
                      timelineSpec: snap.timeline_spec as unknown as Record<string, unknown>,
                      ...(typeof snap.title === 'string' ? { title: snap.title } : {}),
                    },
                    false,
                  );
                }
              });
              const snapRev =
                typeof snap.timeline_spec?.revision === 'number'
                  ? snap.timeline_spec.revision
                  : Math.max(authoritative.revision || 0, conflictRevision ?? 0);
              conflictTitle.current = undefined;
              setBaseRevision(snapRev);
              dispatch({
                type: 'reset',
                spec: finalizeSpec(authoritative),
                previousFocus: currentFocus(),
                clean: true,
              });
              setRemoteUpdate(null);
              setConflictRevision(null);
              saveStateRef.current = 'idle';
              setSaveState('idle');
              setSaveError(null);
              return;
            }
          } catch {
            // A cached graph may predate the conflict. Keep both the user's
            // edits and the original baseline until the authoritative GET works.
          }
        }
        if (
          loadedRef.current &&
          epoch === sessionEpochRef.current &&
          canvasIdRef.current === cid &&
          nodeIdRef.current === targetId
        ) {
          saveStateRef.current = 'conflict';
          setSaveState('conflict');
          setSaveError('读取最新时间轴失败，本地修改已保留，请重新加载');
        }
        return;
      }
      if (conflictRevision != null) setBaseRevision(conflictRevision);
      else if (remoteUpdate) setBaseRevision(remoteUpdate.revision);
      setConflictRevision(null);
      setRemoteUpdate(null);
      saveStateRef.current = 'idle';
      setSaveState('idle');
      setSaveError(null);
      await saveNowRef.current();
    },
    [conflictRevision, currentFocus, remoteUpdate, setBaseRevision, setSavedTitle],
  );

  const toggleTrackMute = useCallback((id: keyof TrackMixMap) => {
    setTrackMix((m) => ({ ...m, [id]: { ...m[id], muted: !m[id].muted } }));
  }, []);
  const toggleTrackSolo = useCallback((id: keyof TrackMixMap) => {
    setTrackMix((m) => ({ ...m, [id]: { ...m[id], solo: !m[id].solo } }));
  }, []);

  const getLatestSpec = useCallback(() => specRef.current, []);
  const getBaseRevision = useCallback(() => baseRevisionRef.current, []);
  const getNodeId = useCallback(() => nodeIdRef.current, []);
  const getSeq = useCallback(() => seqRef.current, []);
  const getSessionEpoch = useCallback(() => sessionEpochRef.current, []);

  return {
    loaded,
    draftJobs: draftJobs.current,
    spec,
    layout,
    commit,
    playbackRef,
    backfillDurations,
    undo,
    redo,
    canUndo: hist.past.length > 0,
    canRedo: hist.future.length > 0,
    dirty,
    load,
    unload,
    adoptRenderedNode,
    advanceRevisionFromRender,
    nodeId,
    baseRevision,
    saveState,
    saveError,
    saveNow,
    conflictRevision,
    resolveConflict,
    remoteUpdate,
    syncRemote,
    selection,
    setSelection,
    trackMix,
    toggleTrackMute,
    toggleTrackSolo,
    getLatestSpec,
    getEditKey,
    getBaseRevision,
    getNodeId,
    getSeq,
    getSessionEpoch,
  };
}

export type TimelineStateApi = ReturnType<typeof useTimelineState>;
