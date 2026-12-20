import {
  type DragEvent,
  lazy,
  memo,
  type MouseEvent,
  Suspense,
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from 'react';
import { createPortal } from 'react-dom';
import {
  Background,
  BackgroundVariant,
  type Connection,
  type FinalConnectionState,
  type IsValidConnection,
  MiniMap,
  type OnConnectEnd,
  type OnConnectStart,
  type OnNodeDrag,
  type OnReconnect,
  Panel,
  PanOnScrollMode,
  ReactFlow,
  ReactFlowProvider,
  type SelectionDragHandler,
  SelectionMode,
  useReactFlow,
  useStore,
  useStoreApi,
} from '@xyflow/react';
import {
  AlertCircle,
  Check,
  CheckCircle2,
  ClipboardPaste,
  Compass,
  Eye,
  Image as ImageIcon,
  Link2,
  MessageCircle,
  MoreHorizontal,
  Music,
  Pencil,
  Radio,
  RotateCcw,
  Send,
  Sparkles,
  Trash2,
  Type,
  Upload,
  Video,
  X,
} from 'lucide-react';
import { BottomTaskComposer } from '@/components/canvas/BottomTaskComposer';
import { CanvasBottomRightControls } from '@/components/canvas/CanvasBottomRightControls';
import { CanvasCreationRail } from '@/components/canvas/CanvasCreationRail';
import { CanvasTopBar } from '@/components/canvas/CanvasTopBar';
import { ScissorEdge } from '@/components/canvas/edges/ScissorEdge';
import { MultiSelectToolbar } from '@/components/canvas/MultiSelectToolbar';
import { GroupNode } from '@/components/canvas/nodes/GroupNode';
import { MediaNode } from '@/components/canvas/nodes/MediaNode';
import { ErrorBoundary } from '@/components/common/ErrorBoundary';
import { Avatar, Badge, Button, IconButton, Kbd } from '@/components/ui';
import {
  isAgentProviderConfigured,
  isVolcengineAgentModel,
} from '@/config/agentPreferences';
import { useCanvasHotkeys } from '@/hooks/useCanvasHotkeys';
import { useCanvasStream } from '@/hooks/useCanvasStream';
import { useEscapeLayer } from '@/hooks/useEscapeLayer';
import { usePresence } from '@/hooks/usePresence';
import { buildUploadedNodeOutput } from '@/api/library';
import { updateCanvasCommentApi } from '@/api/workspace';
import {
  createCanvasCommentApi,
  deleteCanvasCommentApi,
  fetchCanvasPresenceApi,
  replyCanvasCommentApi,
  reportCanvasPresenceApi,
  uploadAssetFile,
} from '@/lib/api';
import { getAvatarGradient } from '@/lib/avatar';
import { resolveActiveCanvasUploadSpace } from '@/lib/canvasUpload';
import { getClientId } from '@/lib/clientId';
import {
  type DropCreateCandidate,
  getCompatibleDropCreateCandidates,
  isDerivedEdge,
  validateCanvasConnection,
} from '@/lib/connectionValidator';
import { dispatchCommentsToAgent } from '@/lib/dispatchCommentToAgent';
import { layoutGraphWithElk } from '@/lib/elkLayout';
import { useI18n } from '@/lib/i18n';
import { LAYERS } from '@/lib/layers';
import { validateMediaUploadFile } from '@/lib/mediaTools';
import { normalizeCanvasShiftWheel } from '@/lib/viewportGeometry';
import { useAuthStore } from '@/store/useAuthStore';
import { runWithoutTemporalHistory, useCanvasStore } from '@/store/useCanvasStore';
import { useChatStreamStore } from '@/store/useChatStreamStore';
import { usePreferencesStore } from '@/store/usePreferencesStore';
import {
  markCanvasInteraction,
  useRuntimeStore,
  type WireDragNodeEligibility,
  type WireDragSession,
} from '@/store/useRuntimeStore';
import type {
  CanvasCommentItem,
  LumenEdge,
  LumenNode,
} from '@/types/canvas';

export { normalizeCanvasShiftWheel };

const CircleToAgentOverlay = lazy(() =>
  import('@/components/canvas/CircleToAgentOverlay').then((m) => ({
    default: m.CircleToAgentOverlay,
  })),
);
const AssetLibraryDrawer = lazy(() =>
  import('@/components/overlays/AssetLibraryDrawer').then((m) => ({
    default: m.AssetLibraryDrawer,
  })),
);
const ShareCanvasModal = lazy(() =>
  import('@/components/overlays/ShareCanvasModal').then((m) => ({
    default: m.ShareCanvasModal,
  })),
);
const NodeSearchModal = lazy(() =>
  import('@/components/overlays/NodeSearchModal').then((m) => ({
    default: m.NodeSearchModal,
  })),
);
const ShortcutsModal = lazy(() =>
  import('@/components/overlays/ShortcutsModal').then((m) => ({
    default: m.ShortcutsModal,
  })),
);
const CharacterCardsModal = lazy(() =>
  import('@/components/overlays/CharacterCardsModal').then((m) => ({
    default: m.CharacterCardsModal,
  })),
);
const SaveTemplateModal = lazy(() =>
  import('@/components/overlays/SaveTemplateModal').then((m) => ({
    default: m.SaveTemplateModal,
  })),
);
const CanvasCommentsModal = lazy(() =>
  import('@/components/overlays/CanvasCommentsModal').then((m) => ({
    default: m.CanvasCommentsModal,
  })),
);
const FullscreenMediaModal = lazy(() =>
  import('@/components/canvas/studios/FullscreenMediaModal').then((m) => ({
    default: m.FullscreenMediaModal,
  })),
);
const ImageStudioModal = lazy(() =>
  import('@/components/canvas/studios/ImageStudioModal').then((m) => ({
    default: m.ImageStudioModal,
  })),
);
const StoryboardPlayerModal = lazy(() =>
  import('@/components/canvas/studios/StoryboardPlayerModal').then((m) => ({
    default: m.StoryboardPlayerModal,
  })),
);
const VideoStudioModal = lazy(() =>
  import('@/components/canvas/studios/VideoStudioModal').then((m) => ({
    default: m.VideoStudioModal,
  })),
);
const AudioStudioModal = lazy(() =>
  import('@/components/canvas/studios/AudioStudioModal').then((m) => ({
    default: m.AudioStudioModal,
  })),
);

function useEverOpened(open: boolean): boolean {
  const [ever, setEver] = useState(open);
  useEffect(() => {
    if (open) setEver(true);
  }, [open]);
  return ever || open;
}

function closeAllCanvasModals(): void {
  const rt = useRuntimeStore.getState();
  if (rt.canvasToolMode === 'annotate') rt.setCanvasToolMode('select');
  rt.setAssetDrawerOpen(false);
  rt.setShareModalOpen(false);
  rt.setSearchModalOpen(false);
  rt.setShortcutsModalOpen(false);
  rt.openCharacterModal(false);
  rt.openSaveTemplateModal(null);
  rt.openCommentsModal(false, null);
  rt.openFullscreenNode(null);
  rt.openImageStudio(null);
  rt.openVideoStudio(null);
  rt.openAudioStudio(null);
  rt.closeStoryboardPlayer();
}

const DeferredCanvasModals = memo(function DeferredCanvasModals({
  getViewportCenter,
  onFocusNode,
}: {
  getViewportCenter: () => { x: number; y: number };
  onFocusNode: (nodeId: string) => void;
}) {
  const annotateActive = useRuntimeStore((s) => s.canvasToolMode === 'annotate');
  const assetDrawerOpen = useRuntimeStore((s) => s.assetDrawerOpen);
  const shareModalOpen = useRuntimeStore((s) => s.shareModalOpen);
  const searchModalOpen = useRuntimeStore((s) => s.searchModalOpen);
  const shortcutsModalOpen = useRuntimeStore((s) => s.shortcutsModalOpen);
  const characterModalOpen = useRuntimeStore((s) => s.characterModalOpen);
  const saveTemplateOpen = useRuntimeStore((s) =>
    Boolean(s.saveTemplateModalNodeIds && s.saveTemplateModalNodeIds.length > 0),
  );
  const commentsModalOpen = useRuntimeStore((s) => s.commentsModalOpen);
  const fullscreenOpen = useRuntimeStore((s) => Boolean(s.fullscreenNodeId));
  const imageStudioOpen = useRuntimeStore((s) => Boolean(s.imageStudioNodeId));
  const videoStudioOpen = useRuntimeStore((s) => Boolean(s.videoStudioNodeId));
  const audioStudioOpen = useRuntimeStore((s) => Boolean(s.audioStudioNodeId));
  const storyboardOpen = useRuntimeStore((s) => s.storyboardOpen);

  const mountAnnotate = useEverOpened(annotateActive);
  const mountAssetDrawer = useEverOpened(assetDrawerOpen);
  const mountShare = useEverOpened(shareModalOpen);
  const mountSearch = useEverOpened(searchModalOpen);
  const mountShortcuts = useEverOpened(shortcutsModalOpen);
  const mountCharacter = useEverOpened(characterModalOpen);
  const mountSaveTemplate = useEverOpened(saveTemplateOpen);
  const mountComments = useEverOpened(commentsModalOpen);
  const mountFullscreen = useEverOpened(fullscreenOpen);
  const mountImageStudio = useEverOpened(imageStudioOpen);
  const mountVideoStudio = useEverOpened(videoStudioOpen);
  const mountAudioStudio = useEverOpened(audioStudioOpen);
  const mountStoryboard = useEverOpened(storyboardOpen);

  return (
    <>
      {mountAnnotate && (
        <Suspense fallback={null}>
          <CircleToAgentOverlay getViewportCenter={getViewportCenter} />
        </Suspense>
      )}
      {mountAssetDrawer && (
        <Suspense fallback={null}>
          <AssetLibraryDrawer getViewportCenter={getViewportCenter} />
        </Suspense>
      )}
      {mountShare && (
        <Suspense fallback={null}>
          <ShareCanvasModal />
        </Suspense>
      )}
      {mountSearch && (
        <Suspense fallback={null}>
          <NodeSearchModal onFocusNode={onFocusNode} />
        </Suspense>
      )}
      {mountShortcuts && (
        <Suspense fallback={null}>
          <ShortcutsModal />
        </Suspense>
      )}
      {mountCharacter && (
        <Suspense fallback={null}>
          <CharacterCardsModal />
        </Suspense>
      )}
      {mountSaveTemplate && (
        <Suspense fallback={null}>
          <SaveTemplateModal />
        </Suspense>
      )}
      {mountComments && (
        <Suspense fallback={null}>
          <CanvasCommentsModal onFocusNode={onFocusNode} />
        </Suspense>
      )}
      {mountFullscreen && (
        <Suspense fallback={null}>
          <FullscreenMediaModal />
        </Suspense>
      )}
      {mountImageStudio && (
        <Suspense fallback={null}>
          <ImageStudioModal />
        </Suspense>
      )}
      {mountVideoStudio && (
        <Suspense fallback={null}>
          <VideoStudioModal />
        </Suspense>
      )}
      {mountAudioStudio && (
        <Suspense fallback={null}>
          <AudioStudioModal />
        </Suspense>
      )}
      {mountStoryboard && (
        <Suspense fallback={null}>
          <StoryboardPlayerModal />
        </Suspense>
      )}
    </>
  );
});

const NODE_TYPES = {
  mediaNode: MediaNode,
  groupNode: GroupNode,
};

const EDGE_TYPES = {
  scissorEdge: ScissorEdge,
};

function getPointerClientCoords(
  event: globalThis.MouseEvent | TouchEvent | MouseEvent,
): { x: number; y: number } | null {
  if ('changedTouches' in event && event.changedTouches && event.changedTouches.length > 0) {
    const t = event.changedTouches[0]!;
    return { x: t.clientX, y: t.clientY };
  }
  if ('touches' in event && event.touches && event.touches.length > 0) {
    const t = event.touches[0]!;
    return { x: t.clientX, y: t.clientY };
  }
  if ('clientX' in event && typeof event.clientX === 'number') {
    return { x: event.clientX, y: event.clientY };
  }
  return null;
}

function findMediaNodeIdAtScreenPoint(clientX: number, clientY: number): string | null {
  if (typeof document === 'undefined' || !Number.isFinite(clientX) || !Number.isFinite(clientY)) {
    return null;
  }
  const stack = document.elementsFromPoint(clientX, clientY);
  const nodes = useCanvasStore.getState().nodes;
  for (const el of stack) {
    const htmlEl = el as HTMLElement;
    // Do NOT pierce through floating toolbars, chrome panels, modals, or popovers onto occluded nodes underneath!
    if (
      htmlEl.closest?.(
        '.react-flow__node-toolbar, .react-flow__panel, [data-canvas-popover], [data-lumen-popover], [aria-modal="true"], header, aside',
      )
    ) {
      return null;
    }
    const wrapper = htmlEl.closest?.('.react-flow__node[data-id]');
    if (!wrapper) continue;
    const nid = wrapper.getAttribute('data-id');
    if (!nid) continue;
    const found = nodes.find((n) => n.id === nid && !n.hidden);
    if (found && found.type === 'mediaNode') {
      return nid;
    }
  }
  return null;
}

function buildPrecomputedWireDragSession(
  anchorNodeId: string,
  handleType: 'source' | 'target',
  excludeEdgeId?: string,
): WireDragSession {
  const { nodes, edges } = useCanvasStore.getState();
  const nodeRuntime = useRuntimeStore.getState().nodeRuntime;
  const eligibilityByNodeId: Record<string, WireDragNodeEligibility> = {};
  for (const nd of nodes) {
    if (nd.hidden || nd.type !== 'mediaNode' || nd.id === anchorNodeId) continue;
    const res = validateCanvasConnection({
      sourceId: handleType === 'source' ? anchorNodeId : nd.id,
      targetId: handleType === 'source' ? nd.id : anchorNodeId,
      nodes,
      edges,
      excludeEdgeId,
      nodeRuntimeById: nodeRuntime,
    });
    eligibilityByNodeId[nd.id] = {
      ok: res.ok,
      reason: res.reason,
      resolvedSlot: res.resolvedSlot,
      adaptationNotice: res.adaptationNotice,
    };
  }
  return {
    anchorNodeId,
    handleType,
    excludeEdgeId,
    eligibilityByNodeId,
  };
}

const WIRE_CURSOR_SLOT_LABELS: Record<string, string> = {
  first_frame: '首帧',
  last_frame: '尾帧',
  reference: '参考',
  audio_drive: '音驱',
  video_ref: '视频参考',
};

const WireDragCursorFeedback = memo(function WireDragCursorFeedback() {
  const session = useRuntimeStore((s) => s.wireDragSession);
  const [hoverState, setHoverState] = useState<{
    x: number;
    y: number;
    hoveredNodeId: string | null;
  } | null>(null);

  useEffect(() => {
    if (!session) {
      setHoverState(null);
      return;
    }
    let rafId: number | null = null;
    let latestX = 0;
    let latestY = 0;

    const flush = () => {
      rafId = null;
      const hid = findMediaNodeIdAtScreenPoint(latestX, latestY);
      const targetId = hid && hid !== session.anchorNodeId ? hid : null;
      if (!targetId) {
        setHoverState((prev) => (prev === null ? prev : null));
        return;
      }
      setHoverState((prev) => {
        if (
          prev &&
          prev.hoveredNodeId === targetId &&
          Math.abs(prev.x - latestX) < 1 &&
          Math.abs(prev.y - latestY) < 1
        ) {
          return prev;
        }
        return { x: latestX, y: latestY, hoveredNodeId: targetId };
      });
    };

    const onMove = (ev: PointerEvent) => {
      latestX = ev.clientX;
      latestY = ev.clientY;
      if (rafId === null) {
        rafId = window.requestAnimationFrame(flush);
      }
    };
    window.addEventListener('pointermove', onMove, { passive: true });
    return () => {
      if (rafId !== null) window.cancelAnimationFrame(rafId);
      window.removeEventListener('pointermove', onMove);
    };
  }, [session]);

  if (!session || !hoverState || !hoverState.hoveredNodeId || typeof document === 'undefined') {
    return null;
  }

  const el = session.eligibilityByNodeId[hoverState.hoveredNodeId];
  if (!el) return null;

  const slotText = el.resolvedSlot ? WIRE_CURSOR_SLOT_LABELS[el.resolvedSlot] : '';

  return createPortal(
    <>
      <style>
        {el.ok
          ? `.react-flow__connection-path { stroke: var(--lm-accent) !important; stroke-width: 2.25px !important; }`
          : `.react-flow__connection-path { stroke: var(--lm-danger) !important; stroke-width: 2px !important; stroke-dasharray: 5 4 !important; }`}
      </style>
      <div
        style={{
          zIndex: LAYERS.CONTEXT_PORTAL,
          left: Math.min(window.innerWidth - 290, hoverState.x + 14),
          top: Math.min(window.innerHeight - 56, hoverState.y + 14),
        }}
        className={`pointer-events-none fixed flex max-w-[276px] items-center gap-1.5 rounded-[8px] border px-2.5 py-1.5 text-[11px] font-medium shadow-lm-lg backdrop-blur-md ${
          el.ok
            ? 'border-accent/45 bg-elevated/96 text-fg'
            : 'border-danger/45 bg-elevated/96 text-danger'
        }`}
      >
        {el.ok ? (
          <>
            <Check className="h-3.5 w-3.5 shrink-0 text-accent" strokeWidth={2.25} />
            <span className=" leading-snug">
              {session.handleType === 'target'
                ? '松手接入为上游输入'
                : slotText
                  ? `松手连接 · 绑定${slotText}`
                  : '松手建立连接'}
              {el.adaptationNotice ? `（${el.adaptationNotice}）` : ''}
            </span>
          </>
        ) : (
          <>
            <AlertCircle className="h-3.5 w-3.5 shrink-0 text-danger" strokeWidth={2} />
            <span className="leading-snug">{el.reason || '当前两节点不支持连接'}</span>
          </>
        )}
      </div>
    </>,
    document.body,
  );
});

interface FlowStageProps {
  stageRef: { readonly current: HTMLElement | null };
  canEdit: boolean;
  snapToGrid: boolean;
  selectionOnDrag: boolean;
  resolvedTheme: 'light' | 'dark';
  isDark: boolean;
  minimapVisible: boolean;
  isValidConnection: IsValidConnection<LumenEdge>;
  onConnectStart: OnConnectStart;
  onConnectEnd: OnConnectEnd;
  onReconnect: OnReconnect<LumenEdge>;
  onReconnectStart: (
    event: MouseEvent,
    edge: LumenEdge,
    handleType: 'source' | 'target',
  ) => void;
  onReconnectEnd: (
    event: globalThis.MouseEvent | TouchEvent,
    edge: LumenEdge,
    handleType: 'source' | 'target',
    connectionState: FinalConnectionState,
  ) => void;
  onPaneClick: (e: MouseEvent) => void;
  onPaneContextMenu: (e: MouseEvent | globalThis.MouseEvent) => void;
  onNodeClick?: (e: MouseEvent, node: LumenNode) => void;
  onNodeDragStart: OnNodeDrag<LumenNode>;
  onNodeDragStop: OnNodeDrag<LumenNode>;
  onSelectionDragStart: SelectionDragHandler<LumenNode>;
  onSelectionDragStop: SelectionDragHandler<LumenNode>;
  onSelectionContextMenu: (e: MouseEvent, nodes: LumenNode[]) => void;
  onNodeEditorFocusChange?: () => void;
}

const DEFAULT_CANVAS_ZOOM = 0.82;
const DEFAULT_FIT_VIEW_OPTIONS = {
  padding: 0.28,
  maxZoom: DEFAULT_CANVAS_ZOOM,
};
const IDLE_TRANSFORM: [number, number, number] = [0, 0, 1];

function isLightCursorFill(hexColor?: string | null): boolean {
  if (!hexColor) return true;
  const m = hexColor.trim().match(/^#([0-9a-fA-F]{3}|[0-9a-fA-F]{6})$/);
  if (!m) return false;
  let hex = m[1];
  if (hex.length === 3) {
    hex = hex[0] + hex[0] + hex[1] + hex[1] + hex[2] + hex[2];
  }
  const r = parseInt(hex.slice(0, 2), 16) / 255;
  const g = parseInt(hex.slice(2, 4), 16) / 255;
  const b = parseInt(hex.slice(4, 6), 16) / 255;
  const toLin = (c: number) => (c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4);
  const lum = 0.2126 * toLin(r) + 0.7152 * toLin(g) + 0.0722 * toLin(b);
  return lum > 0.34;
}

export const ZoomVarSync = memo(function ZoomVarSync({
  stageRef,
}: {
  stageRef?: { readonly current: HTMLElement | null };
}) {
  const rfStore = useStoreApi();
  useEffect(() => {
    let nodesEl: HTMLElement | null = null;
    let lastZoom = -1;
    const applyZoom = (zoom: number) => {
      if (!(zoom > 0) || Math.abs(zoom - lastZoom) < 0.001) return;
      if (!nodesEl || !nodesEl.isConnected) {
        const root = stageRef?.current ?? rfStore.getState().domNode;
        nodesEl =
          (root?.querySelector('.react-flow__nodes') as HTMLElement | null) ??
          (document.querySelector('.react-flow__nodes') as HTMLElement | null);
      }
      if (!nodesEl) return;
      lastZoom = zoom;
      nodesEl.style.setProperty('--lumen-inv-zoom', String(1 / Math.max(0.15, zoom)));
    };
    applyZoom(rfStore.getState().transform[2] || DEFAULT_CANVAS_ZOOM);
    return rfStore.subscribe((state) => {
      applyZoom(state.transform[2]);
    });
  }, [rfStore, stageRef]);
  return null;
});

/**
 * Isolated Collaborator Presence Overlay (`XS-P1-7`):
 * Subscribes to `collaborators`, `followingUserId`, and `spotlightInvite` so team presence
 * heartbeats / SSE updates never re-render the heavy `CanvasInner` orchestrator.
 */
const CollaboratorPresenceOverlay = memo(function CollaboratorPresenceOverlay() {
  const collaborators = useRuntimeStore((s) => s.collaborators);
  const followingUserId = useRuntimeStore((s) => s.followingUserId);
  const setFollowingUserId = useRuntimeStore((s) => s.setFollowingUserId);
  const spotlightInvite = useRuntimeStore((s) => s.spotlightInvite);
  const setSpotlightInvite = useRuntimeStore((s) => s.setSpotlightInvite);
  const { setViewport } = useReactFlow();

  const followedSeenOnlineRef = useRef<string | null>(null);
  const followedLastNameRef = useRef<string>('');
  const prevFollowingUserIdRef = useRef<string | null>(null);
  const absentTimerRef = useRef<number | null>(null);
  const absentTargetRef = useRef<string | null>(null);

  if (prevFollowingUserIdRef.current !== followingUserId) {
    prevFollowingUserIdRef.current = followingUserId;
    followedSeenOnlineRef.current = null;
    followedLastNameRef.current = '';
  }

  const clearFollowAbsentTimer = useCallback(() => {
    if (absentTimerRef.current !== null) {
      window.clearTimeout(absentTimerRef.current);
      absentTimerRef.current = null;
    }
    absentTargetRef.current = null;
  }, []);

  useEffect(() => clearFollowAbsentTimer, [clearFollowAbsentTimer]);

  useEffect(() => {
    followedSeenOnlineRef.current = null;
    followedLastNameRef.current = '';
    clearFollowAbsentTimer();
  }, [followingUserId, clearFollowAbsentTimer]);

  useEffect(() => {
    if (!followingUserId) {
      followedSeenOnlineRef.current = null;
      followedLastNameRef.current = '';
      clearFollowAbsentTimer();
      return;
    }
    const target = collaborators.find((c) => c.user_id === followingUserId);
    if (target) {
      clearFollowAbsentTimer();
      followedSeenOnlineRef.current = followingUserId;
      followedLastNameRef.current = target.nickname || target.username || '';
      void setViewport({ x: target.x, y: target.y, zoom: target.zoom }, { duration: 300 });
      return;
    }
    if (followedSeenOnlineRef.current === followingUserId) {
      clearFollowAbsentTimer();
      const leftName = followedLastNameRef.current;
      followedSeenOnlineRef.current = null;
      followedLastNameRef.current = '';
      setFollowingUserId(null);
      useRuntimeStore
        .getState()
        .showToast(
          leftName
            ? `${leftName} 已离开当前画布，已停止跟随`
            : '被跟随的协作者已离开画布，已停止跟随',
          'info',
        );
      return;
    }
    if (absentTimerRef.current !== null && absentTargetRef.current === followingUserId) {
      return;
    }
    clearFollowAbsentTimer();
    const absentTargetId = followingUserId;
    absentTargetRef.current = absentTargetId;
    absentTimerRef.current = window.setTimeout(() => {
      absentTimerRef.current = null;
      absentTargetRef.current = null;
      if (useRuntimeStore.getState().followingUserId === absentTargetId) {
        setFollowingUserId(null);
        useRuntimeStore.getState().showToast('未检测到该协作者在线，已停止跟随', 'info');
      }
    }, 5000);
  }, [collaborators, followingUserId, setFollowingUserId, setViewport, clearFollowAbsentTimer]);

  if (!followingUserId && !spotlightInvite) return null;

  const followedMember = followingUserId
    ? collaborators.find((c) => c.user_id === followingUserId)
    : undefined;

  return (
    <>
      {followingUserId && (
        <div
          style={{ zIndex: LAYERS.CANVAS_FLOATING }}
          className="lumen-anim-popover pointer-events-auto absolute top-14 right-4 flex items-center gap-2 rounded-[8px] border border-line-strong bg-elevated/95 px-3 py-1.5 text-[12px] font-medium text-fg shadow-lm-md backdrop-blur-md"
        >
          <span
            style={{
              backgroundImage: getAvatarGradient(
                String(followedMember?.user_id ?? followingUserId),
              ),
            }}
            className="inline-flex h-4 w-4 items-center justify-center rounded-full text-[10px] font-semibold text-white"
          >
            <Eye className="h-2.5 w-2.5" />
          </span>
          <span>
            {followedMember
              ? `正在跟随 ${followedMember.nickname || followedMember.username} 的视角`
              : followedSeenOnlineRef.current === followingUserId && followedLastNameRef.current
                ? `正在等待 ${followedLastNameRef.current} 的视角同步…`
                : '正在等待协作者视角同步…'}
          </span>
          <Button
            size="sm"
            variant="secondary"
            onClick={() => setFollowingUserId(null)}
            className="!h-6 !px-2 !text-[11px]"
          >
            停止
          </Button>
        </div>
      )}

      {spotlightInvite && !followingUserId && (
        <div
          style={{ zIndex: LAYERS.CANVAS_FLOATING }}
          className="lumen-anim-popover pointer-events-auto absolute top-14 right-4 flex items-center gap-2 rounded-[8px] border border-line-strong bg-elevated/95 px-3 py-1.5 text-[12px] text-fg shadow-lm-md backdrop-blur-md"
        >
          <Avatar
            src={spotlightInvite.avatar_url}
            name={spotlightInvite.nickname || spotlightInvite.username}
            seed={String(spotlightInvite.user_id)}
            size={20}
          />
          <Radio className="h-3.5 w-3.5 text-accent" />
          <span>{spotlightInvite.nickname || spotlightInvite.username} 邀请你同步查看当前区域</span>
          <Button
            size="sm"
            variant="primary"
            onClick={() => {
              setFollowingUserId(spotlightInvite.user_id);
              setSpotlightInvite(null);
            }}
            className="!h-6 !px-2.5 !text-[11px]"
          >
            跟随
          </Button>
          <IconButton
            size="xs"
            aria-label="关闭邀请"
            onClick={() => setSpotlightInvite(null)}
          >
            <X className="h-3.5 w-3.5" />
          </IconButton>
        </div>
      )}
    </>
  );
});

function parseGhostPoint(raw: unknown): { x: number; y: number } | null {
  if (!raw || typeof raw !== 'object') return null;
  const r = raw as Record<string, unknown>;
  if (typeof r.x === 'number' && Number.isFinite(r.x) && typeof r.y === 'number' && Number.isFinite(r.y)) {
    return { x: r.x, y: r.y };
  }
  return null;
}

function parseGhostBbox(
  raw: unknown,
): { x: number; y: number; w: number; h: number } | null {
  if (!raw || typeof raw !== 'object') return null;
  const r = raw as Record<string, unknown>;
  if (
    typeof r.x === 'number' &&
    Number.isFinite(r.x) &&
    typeof r.y === 'number' &&
    Number.isFinite(r.y) &&
    typeof r.w === 'number' &&
    Number.isFinite(r.w) &&
    r.w > 0 &&
    typeof r.h === 'number' &&
    Number.isFinite(r.h) &&
    r.h > 0
  ) {
    return { x: r.x, y: r.y, w: r.w, h: r.h };
  }
  return null;
}

function computeGhostArrowPoly(
  start: { x: number; y: number },
  end: { x: number; y: number },
  headSize: number,
): string {
  const angle = Math.atan2(end.y - start.y, end.x - start.x);
  const spread = Math.PI / 6;
  const x1 = end.x;
  const y1 = end.y;
  const x2 = x1 - Math.cos(angle - spread) * headSize;
  const y2 = y1 - Math.sin(angle - spread) * headSize;
  const x3 = x1 - Math.cos(angle + spread) * headSize;
  const y3 = y1 - Math.sin(angle + spread) * headSize;
  return `${x1.toFixed(1)},${y1.toFixed(1)} ${x2.toFixed(1)},${y2.toFixed(1)} ${x3.toFixed(1)},${y3.toFixed(1)}`;
}

/**
 * Lightweight 35%-opacity Ghost Replay overlay of Circle-to-Agent annotations while a run
 * executes or when hovering a user message's `N 处标记` badge.
 */
const AnnotationGhostOverlay = memo(function AnnotationGhostOverlay() {
  const hoveredAnnotations = useRuntimeStore((s) => s.hoveredAnnotations);
  const activeRunAnnotations = useRuntimeStore((s) => s.activeRunAnnotations);
  const canvasToolMode = useRuntimeStore((s) => s.canvasToolMode);
  const items =
    canvasToolMode === 'annotate'
      ? null
      : hoveredAnnotations && hoveredAnnotations.length > 0
        ? hoveredAnnotations
        : activeRunAnnotations?.items && activeRunAnnotations.items.length > 0
          ? activeRunAnnotations.items
          : null;
  const transform = useStore((s) => (items ? s.transform : IDLE_TRANSFORM));

  if (!items || items.length === 0) return null;

  const [tx, ty, zoom] = transform;
  const invZoom = 1 / Math.max(0.15, zoom);

  return (
    <div
      aria-hidden="true"
      style={{ zIndex: LAYERS.CANVAS_FLOATING - 1 }}
      className="pointer-events-none absolute inset-0 overflow-visible opacity-35 transition-opacity duration-200"
    >
      <svg className="pointer-events-none absolute inset-0 h-full w-full overflow-visible">
        <g transform={`translate(${tx}, ${ty}) scale(${zoom})`}>
          {items.map((raw, idx) => {
            const num = typeof raw.index === 'number' ? raw.index : idx + 1;
            const kind = typeof raw.kind === 'string' ? raw.kind : 'point';
            const color =
              typeof raw.color === 'string' && raw.color.trim() ? raw.color.trim() : '#F97316';
            const bbox = parseGhostBbox(raw.bbox);
            const start = parseGhostPoint(raw.start);
            const end = parseGhostPoint(raw.end);
            const anchor =
              parseGhostPoint(raw.point_anchor) ??
              (typeof raw.x === 'number' && typeof raw.y === 'number'
                ? { x: raw.x, y: raw.y }
                : null);

            const badgeR = 11 * invZoom;
            const badgeFont = 11 * invZoom;

            if (kind === 'arrow' && start && end) {
              const headSize = 14 * invZoom;
              const poly = computeGhostArrowPoly(start, end, headSize);
              return (
                <g key={`ghost_ann_${idx}`}>
                  <line
                    x1={start.x}
                    y1={start.y}
                    x2={end.x}
                    y2={end.y}
                    stroke={color}
                    strokeWidth={3.2 * invZoom}
                    strokeLinecap="round"
                    strokeDasharray={`${8 * invZoom} ${5 * invZoom}`}
                  />
                  <polygon points={poly} fill={color} />
                  <circle
                    cx={start.x}
                    cy={start.y}
                    r={badgeR}
                    fill={color}
                    stroke="#FFFFFF"
                    strokeWidth={1.6 * invZoom}
                  />
                  <text
                    x={start.x}
                    y={start.y + badgeFont * 0.36}
                    textAnchor="middle"
                    fill="#FFFFFF"
                    fontSize={badgeFont}
                    fontWeight="700"
                  >
                    {num}
                  </text>
                </g>
              );
            }

            if (bbox) {
              return (
                <g key={`ghost_ann_${idx}`}>
                  <rect
                    x={bbox.x}
                    y={bbox.y}
                    width={bbox.w}
                    height={bbox.h}
                    rx={12 * invZoom}
                    fill={color}
                    fillOpacity={0.22}
                    stroke={color}
                    strokeWidth={2.5 * invZoom}
                    strokeDasharray={`${8 * invZoom} ${5 * invZoom}`}
                  />
                  <circle
                    cx={bbox.x}
                    cy={bbox.y}
                    r={badgeR}
                    fill={color}
                    stroke="#FFFFFF"
                    strokeWidth={1.6 * invZoom}
                  />
                  <text
                    x={bbox.x}
                    y={bbox.y + badgeFont * 0.36}
                    textAnchor="middle"
                    fill="#FFFFFF"
                    fontSize={badgeFont}
                    fontWeight="700"
                  >
                    {num}
                  </text>
                </g>
              );
            }

            if (anchor) {
              return (
                <g key={`ghost_ann_${idx}`}>
                  <circle
                    cx={anchor.x}
                    cy={anchor.y}
                    r={18 * invZoom}
                    fill={color}
                    fillOpacity={0.18}
                    stroke={color}
                    strokeWidth={2 * invZoom}
                    strokeDasharray={`${5 * invZoom} ${4 * invZoom}`}
                  />
                  <circle
                    cx={anchor.x}
                    cy={anchor.y}
                    r={badgeR}
                    fill={color}
                    stroke="#FFFFFF"
                    strokeWidth={1.6 * invZoom}
                  />
                  <text
                    x={anchor.x}
                    y={anchor.y + badgeFont * 0.36}
                    textAnchor="middle"
                    fill="#FFFFFF"
                    fontSize={badgeFont}
                    fontWeight="700"
                  >
                    {num}
                  </text>
                </g>
              );
            }

            return null;
          })}
        </g>
      </svg>
    </div>
  );
});

function computePureCanvasBottomClearancePx(stageEl: HTMLElement | null): number {
  if (useCanvasStore.getState().receptionOpen) return 0;
  const rt = useRuntimeStore.getState();
  const hasWaitingApproval =
    rt.activeRunStatus === 'waiting_approval' ||
    rt.composerBanner?.kind === 'waiting_approval' ||
    Object.values(rt.activeRunsByThread).some((r) => r.status === 'waiting_approval');
  const hasLivePill =
    Object.keys(useChatStreamStore.getState().streamingByThread).length > 0 ||
    Object.values(rt.activeRunsByThread).some(
      (r) =>
        r.status === 'running' ||
        r.status === 'planning' ||
        r.status === 'waiting_generation',
    );
  const hasPendingDeletes = rt.pendingConfirmations.some(
    (c) => c.status === 'pending' || c.status === 'executing',
  );
  const hasTallFloatingCard =
    Boolean(rt.floatingAgentCard) ||
    (hasWaitingApproval && !rt.waitingApprovalMinimized) ||
    hasPendingDeletes;
  if (!hasTallFloatingCard && !hasLivePill) return 0;

  const stageH = stageEl?.getBoundingClientRect().height || window.innerHeight;
  const stackEl =
    typeof document !== 'undefined'
      ? document.querySelector<HTMLElement>('[data-bottom-composer-stack="true"]')
      : null;
  const measuredStackH = stackEl ? Math.round(stackEl.getBoundingClientRect().height) : 0;
  const targetPx =
    measuredStackH > 0 ? measuredStackH + 96 : hasTallFloatingCard ? 280 : 156;
  return Math.min(Math.round(stageH * 0.56), Math.max(140, targetPx));
}

function willSingleNodeOpenBottomParamDock(
  target: LumenNode | undefined,
  allNodes: readonly LumenNode[],
): boolean {
  if (!target || target.type !== 'mediaNode' || target.hidden) return false;
  const cs = useCanvasStore.getState();
  if (!cs.canEditActiveCanvas || target.data.locked) return false;
  const rt = useRuntimeStore.getState();
  if (rt.nodeRuntime[target.id]?.lockedByAgent) return false;
  const rawOut = target.data.output as Record<string, unknown> | undefined;
  const isUploaded = Boolean(
    target.data.params?.is_uploaded ||
      target.data.params?.source === 'upload' ||
      rawOut?.source === 'upload' ||
      rawOut?.is_uploaded,
  );
  if (isUploaded && target.data.modality !== 'text') return false;
  const hasTimelineSpec = Boolean(
    target.data.modality === 'video' &&
      ((target.data.timelineSpec && typeof target.data.timelineSpec === 'object') ||
        (target.data.params?.timeline_spec &&
          typeof target.data.params.timeline_spec === 'object')),
  );
  if (hasTimelineSpec) return false;

  let selectedMediaCount = 0;
  let selectedId = '';
  for (let i = 0; i < allNodes.length; i += 1) {
    const n = allNodes[i];
    if (n.selected && !n.hidden && n.type === 'mediaNode') {
      selectedMediaCount += 1;
      selectedId = n.id;
      if (selectedMediaCount > 1) return false;
    }
  }
  return selectedMediaCount === 0 || selectedId === target.id;
}

/**
 * Subtle Agent Cursor rendered in ReactFlow flow coordinates and glided smoothly
 * over 280ms in flow space while staying zero-lag during viewport pan/zoom.
 */
const AgentCursorOverlay = memo(function AgentCursorOverlay() {
  const agentCursor = useRuntimeStore((s) => s.agentCursor);
  const agentAppearance = useCanvasStore((s) => s.canvasSettings.agent_appearance ?? 'character');
  const graphMetaVersion = useCanvasStore((s) => (agentCursor ? s.graphMetaVersion : -1));
  const transform = useStore((s) => (agentCursor ? s.transform : IDLE_TRANSFORM));

  const [tx, ty, zoom] = transform;
  const effectiveZoom = Math.max(0.15, zoom);

  const headerClearanceMarginPx = useMemo(() => {
    void graphMetaVersion;
    if (!agentCursor) return undefined;
    const curNodes = useCanvasStore.getState().nodes;
    const rawNodeId = (agentCursor as unknown as { nodeId?: string }).nodeId;
    let targetNode: LumenNode | undefined;
    if (typeof rawNodeId === 'string' && rawNodeId.trim()) {
      targetNode = curNodes.find(
        (n) => !n.hidden && n.type === 'mediaNode' && n.id === rawNodeId.trim(),
      );
    }
    if (!targetNode) {
      let bestAbsOffset = Infinity;
      for (let i = 0; i < curNodes.length; i += 1) {
        const n = curNodes[i];
        if (n.hidden || n.type !== 'mediaNode') continue;
        const nw = n.measured?.width ?? n.data.cardWidth ?? 336;
        if (agentCursor.x < n.position.x - 48 || agentCursor.x > n.position.x + nw + 48) {
          continue;
        }
        const cursorFromTopPx = (agentCursor.y - n.position.y) * effectiveZoom;
        if (cursorFromTopPx >= -44 && cursorFromTopPx <= 36) {
          const absOffset = Math.abs(cursorFromTopPx);
          if (absOffset < bestAbsOffset) {
            bestAbsOffset = absOffset;
            targetNode = n;
          }
        }
      }
    }
    if (!targetNode || targetNode.type !== 'mediaNode') return undefined;
    const nh = targetNode.measured?.height ?? targetNode.data.cardHeight ?? 200;
    const cardScreenH = nh * effectiveZoom;
    const desiredClearancePx = Math.min(16, Math.max(8, Math.round(cardScreenH * 0.35)));
    const cursorFromTopPx = (agentCursor.y - targetNode.position.y) * effectiveZoom;
    if (cursorFromTopPx >= -44 && cursorFromTopPx < desiredClearancePx) {
      return Math.round(desiredClearancePx - cursorFromTopPx);
    }
    return undefined;
  }, [agentCursor, effectiveZoom, graphMetaVersion]);

  if (!agentCursor) return null;

  const invZoom = 1 / effectiveZoom;
  const color = agentCursor.color || '#5E63F0';
  const useDarkPillInk = isLightCursorFill(color);
  const isDotMode = agentAppearance === 'dot';

  return (
    <div
      aria-hidden="true"
      style={{ zIndex: LAYERS.CANVAS_FLOATING }}
      className="pointer-events-none absolute inset-0 overflow-visible"
    >
      <div
        style={{
          transform: `translate3d(${tx}px, ${ty}px, 0) scale(${zoom})`,
          transformOrigin: '0 0',
        }}
      >
        <div
          style={{
            transform: `translate3d(${agentCursor.x}px, ${agentCursor.y}px, 0) scale(${invZoom})`,
            transformOrigin: '0 0',
          }}
          className="transition-transform duration-280 ease-[var(--ease-out-smooth)] will-change-transform"
        >
          {isDotMode ? (
            <div
              style={
                headerClearanceMarginPx !== undefined
                  ? { marginTop: `${headerClearanceMarginPx}px` }
                  : undefined
              }
              className="relative flex h-4 w-4 -translate-x-1/2 -translate-y-1/2 items-center justify-center"
            >
              <span
                style={{ backgroundColor: color }}
                className="absolute inline-flex h-full w-full animate-ping rounded-full opacity-55"
              />
              <span
                style={{ backgroundColor: color }}
                className="relative inline-flex h-3 w-3 rounded-full ring-2 ring-white shadow-lm-sm"
              />
            </div>
          ) : (
            <div
              style={
                headerClearanceMarginPx !== undefined
                  ? { marginTop: `${headerClearanceMarginPx}px` }
                  : undefined
              }
              className="relative flex items-start"
            >
              <svg
                width="18"
                height="18"
                viewBox="0 0 20 20"
                fill="none"
                className="-translate-x-0.5 -translate-y-0.5 drop-shadow-[0_2px_6px_rgba(0,0,0,0.35)]"
              >
                <path
                  d="M3.2 2.6L16.8 9.2L10.6 11.1L8.4 17.2L3.2 2.6Z"
                  fill={color}
                  stroke="white"
                  strokeWidth="1.5"
                  strokeLinejoin="round"
                />
              </svg>
              <div
                style={{ backgroundColor: color }}
                className={`ml-1 mt-2 flex max-w-[196px] items-center gap-1 rounded-full px-2.5 py-0.5 text-[11px] font-medium shadow-lm-md ${
                  useDarkPillInk
                    ? 'text-[#0f1117] ring-1 ring-black/15'
                    : 'text-white ring-1 ring-white/25'
                }`}
              >
                <Sparkles className="h-2.5 w-2.5 shrink-0" />
                <span className="truncate">{agentCursor.label}</span>
              </div>
            </div>
          )}
        </div>
      </div>
    </div>
  );
});

// Isolated ReactFlow stage: ONLY this component subscribes to high-frequency node position updates!
const FlowStage = memo(function FlowStage({
  stageRef,
  canEdit,
  snapToGrid,
  selectionOnDrag,
  resolvedTheme,
  isDark,
  minimapVisible,
  isValidConnection,
  onConnectStart,
  onConnectEnd,
  onReconnect,
  onReconnectStart,
  onReconnectEnd,
  onPaneClick,
  onPaneContextMenu,
  onNodeClick,
  onNodeDragStart,
  onNodeDragStop,
  onSelectionDragStart,
  onSelectionDragStop,
  onSelectionContextMenu,
  onNodeEditorFocusChange,
}: FlowStageProps) {
  const nodes = useCanvasStore((s) => s.nodes);
  const edges = useCanvasStore((s) => s.edges);
  const onNodesChange = useCanvasStore((s) => s.onNodesChange);
  const onEdgesChange = useCanvasStore((s) => s.onEdgesChange);
  const onConnect = useCanvasStore((s) => s.onConnect);
  const isInteractive = useStore(
    (s) => s.nodesDraggable || s.nodesConnectable || s.elementsSelectable,
  );
  const canvasInteractiveLocked = useRuntimeStore((s) => s.canvasInteractiveLocked);
  const spacePanning = useRuntimeStore((s) => s.spacePanning);
  const isRefPicking = useRuntimeStore((s) => Boolean(s.refPickSession));
  const effectiveSelectionOnDrag =
    selectionOnDrag && !canvasInteractiveLocked && isInteractive && !isRefPicking;
  const minimapPresence = usePresence(minimapVisible, 180);

  return (
    <div
      onPointerDownCapture={(e) => {
        if ((e.target as HTMLElement | null)?.closest('.react-flow')) {
          markCanvasInteraction();
        }
      }}
      onKeyDownCapture={(e) => {
        if ((e.target as HTMLElement | null)?.closest('.react-flow')) {
          markCanvasInteraction();
        }
      }}
      onFocusCapture={(e) => {
        const tgt = e.target as HTMLElement | null;
        if (
          tgt &&
          (tgt.tagName === 'INPUT' || tgt.tagName === 'TEXTAREA' || tgt.isContentEditable) &&
          tgt.closest('.react-flow__node[data-id]')
        ) {
          markCanvasInteraction();
          onNodeEditorFocusChange?.();
        }
      }}
      onBlurCapture={(e) => {
        const tgt = e.target as HTMLElement | null;
        if (
          tgt &&
          (tgt.tagName === 'INPUT' || tgt.tagName === 'TEXTAREA' || tgt.isContentEditable) &&
          tgt.closest('.react-flow__node[data-id]')
        ) {
          onNodeEditorFocusChange?.();
        }
      }}
      onWheelCapture={(e) => {
        normalizeCanvasShiftWheel(e);
        if ((e.target as HTMLElement | null)?.closest('.react-flow')) {
          markCanvasInteraction();
        }
      }}
      className={`h-full w-full ${spacePanning ? 'lumen-hand-panning' : ''} ${
        isRefPicking ? 'lumen-ref-picking' : ''
      }`}
    >
      <ReactFlow
        nodes={nodes}
        edges={edges}
        nodeTypes={NODE_TYPES}
        edgeTypes={EDGE_TYPES}
        onNodesChange={onNodesChange}
        onEdgesChange={onEdgesChange}
        onConnect={onConnect}
        connectOnClick={false}
        connectionDragThreshold={6}
        isValidConnection={isValidConnection}
        connectionRadius={32}
        onConnectStart={onConnectStart}
        onConnectEnd={onConnectEnd}
        edgesReconnectable={canEdit && !canvasInteractiveLocked && !isRefPicking}
        reconnectRadius={22}
        onReconnect={onReconnect}
        onReconnectStart={onReconnectStart}
        onReconnectEnd={onReconnectEnd}
        onPaneClick={onPaneClick}
        onPaneContextMenu={onPaneContextMenu}
        onNodeClick={onNodeClick}
        onMoveStart={(e) => {
          // Only record genuine user pan/zoom gestures, never programmatic fitView/setViewport
          if (e) markCanvasInteraction();
        }}
        onNodeDragStart={onNodeDragStart}
        onNodeDragStop={onNodeDragStop}
        onSelectionDragStart={onSelectionDragStart}
        onSelectionDragStop={onSelectionDragStop}
        onSelectionContextMenu={onSelectionContextMenu}
        snapToGrid={snapToGrid}
        snapGrid={[20, 20]}
        deleteKeyCode={null}
        panActivationKeyCode={null}
        panOnDrag={spacePanning || isRefPicking || !effectiveSelectionOnDrag ? true : [1]}
        panOnScroll
        panOnScrollMode={PanOnScrollMode.Free}
        panOnScrollSpeed={0.8}
        zoomOnScroll={false}
        zoomOnPinch
        zoomActivationKeyCode={['Control', 'Meta']}
        zoomOnDoubleClick={false}
        nodesDraggable={canEdit && !canvasInteractiveLocked && !spacePanning && !isRefPicking}
        nodesConnectable={canEdit && !canvasInteractiveLocked && !isRefPicking}
        elementsSelectable={!canvasInteractiveLocked && !isRefPicking}
        selectionOnDrag={!spacePanning && effectiveSelectionOnDrag}
        selectionMode={SelectionMode.Partial}
        colorMode={resolvedTheme}
        onlyRenderVisibleElements={nodes.length > 55}
        defaultViewport={{ x: 0, y: 0, zoom: DEFAULT_CANVAS_ZOOM }}
        fitView
        fitViewOptions={DEFAULT_FIT_VIEW_OPTIONS}
        minZoom={0.15}
        maxZoom={2.2}
        proOptions={{ hideAttribution: true }}
      >
        <ZoomVarSync stageRef={stageRef} />
        <AnnotationGhostOverlay />
        <AgentCursorOverlay />
        <Background
          variant={BackgroundVariant.Dots}
          gap={20}
          size={1}
          color="var(--lm-canvas-dot)"
        />
        {minimapPresence.mounted && (
          <Panel
            position="bottom-right"
            style={{ zIndex: LAYERS.CANVAS_CHROME }}
            className="!m-0 !mr-3 !mb-15"
          >
            <div
              className={`origin-bottom-right flex w-[224px] flex-col gap-1.5 rounded-[14px] border border-line-strong/70 bg-elevated/90 p-2 shadow-lm-md backdrop-blur-xl transition-[opacity,transform] duration-180 ease-[var(--ease-out-smooth)] ${
                minimapPresence.active
                  ? 'translate-y-0 scale-100 opacity-100'
                  : 'pointer-events-none translate-y-1.5 scale-98 opacity-0'
              }`}
            >
              <MiniMap
                pannable
                zoomable
                bgColor={isDark ? '#11141c' : '#f8f9fc'}
                maskColor={isDark ? 'rgba(6,7,10,0.58)' : 'rgba(15,18,28,0.06)'}
                maskStrokeColor="var(--lm-accent)"
                maskStrokeWidth={1.5}
                style={{ width: 206, height: 120 }}
                className="!relative !inset-auto !m-0 !overflow-hidden !rounded-[10px] !border !border-line"
              />
            </div>
          </Panel>
        )}
      </ReactFlow>
    </div>
  );
});

function CanvasInner() {
  const activeCanvasId = useCanvasStore((s) => s.activeCanvasId);
  const activeSpaceType = useCanvasStore((s) => s.activeSpaceType);
  const canEditActiveCanvas = useCanvasStore((s) => s.canEditActiveCanvas);
  const clipboardCount = useCanvasStore((s) => s.clipboardNodes.length);
  const canvasSettings = useCanvasStore((s) => s.canvasSettings);
  const setServerComments = useCanvasStore((s) => s.setServerComments);
  const batchPersistNodeGeometry = useCanvasStore((s) => s.batchPersistNodeGeometry);
  const addNode = useCanvasStore((s) => s.addNode);
  const pasteClipboardNodes = useCanvasStore((s) => s.pasteClipboardNodes);
  const setGraph = useCanvasStore((s) => s.setGraph);
  const isCanvasEmpty = useCanvasStore((s) => s.nodes.length === 0);
  const graphMetaVersion = useCanvasStore((s) => s.graphMetaVersion);
  const nodesSelectionActive = useStore((s) => s.nodesSelectionActive);
  const hasMultiSelect = useMemo(() => {
    void graphMetaVersion;
    let count = 0;
    for (const n of useCanvasStore.getState().nodes) {
      if (n.selected && !n.hidden && n.type === 'mediaNode') {
        count += 1;
        if (count >= 2) return true;
      }
    }
    return count === 1 && nodesSelectionActive;
  }, [graphMetaVersion, nodesSelectionActive]);
  const [isDragging, setIsDragging] = useState(false);

  const minimapVisible = useRuntimeStore((s) => s.minimapVisible);
  const canvasToolMode = useRuntimeStore((s) => s.canvasToolMode);
  const setCanvasToolMode = useRuntimeStore((s) => s.setCanvasToolMode);
  const setNodeRuntime = useRuntimeStore((s) => s.setNodeRuntime);
  const setComposerBanner = useRuntimeStore((s) => s.setComposerBanner);
  const triggerCanvasUpload = useRuntimeStore((s) => s.triggerCanvasUpload);
  const setCollaborators = useRuntimeStore((s) => s.setCollaborators);
  const localEditingNodeId = useRuntimeStore((s) => s.localEditingNodeId);
  const imageStudioNodeId = useRuntimeStore((s) => s.imageStudioNodeId);
  const videoStudioNodeId = useRuntimeStore((s) => s.videoStudioNodeId);
  const fullscreenNodeId = useRuntimeStore((s) => s.fullscreenNodeId);
  const fullscreenStartEdit = useRuntimeStore((s) => s.fullscreenStartEdit);
  const refPickSession = useRuntimeStore((s) => s.refPickSession);
  const cancelRefPickSession = useRuntimeStore((s) => s.cancelRefPickSession);
  const viewportFocusRequest = useRuntimeStore((s) => s.viewportFocusRequest);
  const requestViewportFocus = useRuntimeStore((s) => s.requestViewportFocus);
  const viewportSuggestion = useRuntimeStore((s) => s.viewportSuggestion);
  const setViewportSuggestion = useRuntimeStore((s) => s.setViewportSuggestion);
  const pulseFlashingNodes = useRuntimeStore((s) => s.pulseFlashingNodes);
  const onConnectEdge = useCanvasStore((s) => s.onConnect);
  const removeEdgeById = useCanvasStore((s) => s.removeEdge);
  const draggingNodeIdsRef = useRef<string[]>([]);
  const stageRef = useRef<HTMLElement | null>(null);

  const user = useAuthStore((s) => s.user);
  const resolvedTheme = usePreferencesStore((s) => s.resolvedTheme);
  const { t } = useI18n();
  const isDark = resolvedTheme === 'dark';

  useCanvasStream(activeCanvasId);

  const { fitView, screenToFlowPosition, setCenter, getViewport, setViewport } = useReactFlow();

  // Blank-canvas Right-Click Quick Menu
  const [paneMenu, setPaneMenu] = useState<{
    screenX: number;
    screenY: number;
    flowX: number;
    flowY: number;
  } | null>(null);

  // Drop-wire-on-empty-canvas Quick Create & Auto-Connect Menu
  const [wireDropMenu, setWireDropMenu] = useState<{
    screenX: number;
    screenY: number;
    flowX: number;
    flowY: number;
    anchorNodeId: string;
    anchorTitle: string;
    direction: 'downstream' | 'upstream';
    candidates: DropCreateCandidate[];
  } | null>(null);
  const connectStartScreenRef = useRef<{ x: number; y: number } | null>(null);
  const pendingDragArmCleanupRef = useRef<(() => void) | null>(null);
  const lastWireDropOpenedAtRef = useRef<number>(0);
  const reconnectHandledRef = useRef<boolean>(false);
  const reconnectingEdgeIdRef = useRef<string | null>(null);

  useEffect(() => {
    return () => {
      pendingDragArmCleanupRef.current?.();
      pendingDragArmCleanupRef.current = null;
    };
  }, []);

  // Comment draft pin & active discussion popover
  const [draftPin, setDraftPin] = useState<{
    flowX: number;
    flowY: number;
    screenX: number;
    screenY: number;
    nodeId?: string | null;
    nodeTitle?: string | null;
  } | null>(null);
  const [draftPinText, setDraftPinText] = useState('');
  const [submittingPinMode, setSubmittingPinMode] = useState<'comment' | 'agent' | null>(null);
  const submittingPinRef = useRef(false);
  const [activeCommentId, setActiveCommentId] = useState<string | null>(null);
  const [replyText, setReplyText] = useState('');
  const [submittingReply, setSubmittingReply] = useState(false);
  const submittingReplyRef = useRef(false);
  const sendingCommentRef = useRef<Set<string>>(new Set());
  const [togglingCommentResolve, setTogglingCommentResolve] = useState(false);
  const [editingCommentId, setEditingCommentId] = useState<string | null>(null);
  const [editingCommentText, setEditingCommentText] = useState('');

  useEffect(() => {
    if (!canEditActiveCanvas) {
      setPaneMenu(null);
      setWireDropMenu(null);
      setDraftPin(null);
      setDraftPinText('');
      setEditingCommentId(null);
      setEditingCommentText('');
      setReplyText('');
    }
  }, [canEditActiveCanvas]);

  const restoreTargetSelection = useCallback((targetNodeId: string) => {
    const curNodes = useCanvasStore.getState().nodes;
    useCanvasStore.getState().onNodesChange(
      curNodes.map((n) => ({
        id: n.id,
        type: 'select' as const,
        selected: n.id === targetNodeId,
      })),
    );
  }, []);

  const handleConfirmRefPick = useCallback(() => {
    if (!useCanvasStore.getState().canEditActiveCanvas) {
      cancelRefPickSession();
      return;
    }
    const sess = useRuntimeStore.getState().refPickSession;
    if (!sess) return;

    if (sess.onConfirmIds) {
      sess.onConfirmIds(sess.selectedSourceIds);
      cancelRefPickSession();
      if (!sess.targetNodeId.startsWith('__')) {
        restoreTargetSelection(sess.targetNodeId);
      }
      return;
    }

    const { nodes: curNodes, edges: curEdges } = useCanvasStore.getState();
    const allowedSet = new Set(sess.allowedModalities);
    const chosenSet = new Set(sess.selectedSourceIds);
    const nodeModalityById = new Map<string, string>();
    for (const nd of curNodes) {
      if (nd.type === 'mediaNode') {
        nodeModalityById.set(nd.id, nd.data.modality);
      }
    }

    const existingSources = new Set<string>();
    for (const ed of curEdges) {
      if (ed.target !== sess.targetNodeId) continue;
      if (isDerivedEdge(ed)) continue;
      const srcMod = nodeModalityById.get(ed.source);
      if (srcMod && allowedSet.has(srcMod as 'text' | 'image' | 'video' | 'audio')) {
        if (!chosenSet.has(ed.source)) {
          removeEdgeById(ed.id);
        } else {
          existingSources.add(ed.source);
        }
      }
    }

    for (const srcId of sess.selectedSourceIds) {
      if (!existingSources.has(srcId)) {
        onConnectEdge({
          source: srcId,
          target: sess.targetNodeId,
          sourceHandle: null,
          targetHandle: null,
        });
      }
    }

    cancelRefPickSession();
    if (!sess.targetNodeId.startsWith('__')) {
      restoreTargetSelection(sess.targetNodeId);
    }
  }, [cancelRefPickSession, onConnectEdge, removeEdgeById, restoreTargetSelection]);

  const handleCancelRefPick = useCallback(() => {
    const sess = useRuntimeStore.getState().refPickSession;
    cancelRefPickSession();
    if (sess && !sess.targetNodeId.startsWith('__')) {
      restoreTargetSelection(sess.targetNodeId);
    }
  }, [cancelRefPickSession, restoreTargetSelection]);

  useEscapeLayer(
    Boolean(refPickSession),
    () => {
      handleCancelRefPick();
      return true;
    },
    LAYERS.INLINE_POPOVER,
  );

  useEffect(() => {
    if (!refPickSession) return;
    setPaneMenu(null);
    const onKey = (e: KeyboardEvent) => {
      if (
        e.defaultPrevented ||
        e.shiftKey ||
        e.isComposing ||
        e.keyCode === 229 ||
        document.querySelector('[aria-modal="true"]')
      ) {
        return;
      }
      if (
        e.target instanceof HTMLElement &&
        (e.target.tagName === 'INPUT' ||
          e.target.tagName === 'TEXTAREA' ||
          e.target.isContentEditable)
      ) {
        return;
      }
      if (e.key === 'Enter') {
        e.preventDefault();
        handleConfirmRefPick();
      }
    };
    window.addEventListener('keydown', onKey, true);
    return () => window.removeEventListener('keydown', onKey, true);
  }, [refPickSession, handleConfirmRefPick]);

  useEscapeLayer(
    Boolean(paneMenu || wireDropMenu || draftPin),
    () => {
      setPaneMenu(null);
      setWireDropMenu(null);
      setDraftPin(null);
      return true;
    },
    LAYERS.CONTEXT_PORTAL,
  );

  useEscapeLayer(
    Boolean(activeCommentId),
    () => {
      setActiveCommentId(null);
      return true;
    },
    LAYERS.CANVAS_FLOATING,
  );

  // Close blank-canvas context menu / wire drop menu / draft pin / active comment popover when clicking anywhere outside
  useEffect(() => {
    if (!paneMenu && !wireDropMenu && !draftPin && !activeCommentId) return;
    const onDown = (e: PointerEvent) => {
      const target = e.target as HTMLElement | null;
      if (!target?.closest('[data-canvas-popover="true"]')) {
        setPaneMenu(null);
        setWireDropMenu(null);
        setDraftPin(null);
        setActiveCommentId(null);
      }
    };
    window.addEventListener('pointerdown', onDown, true);
    return () => {
      window.removeEventListener('pointerdown', onDown, true);
    };
  }, [paneMenu, wireDropMenu, draftPin, activeCommentId]);

  const getViewportCenter = useCallback(() => {
    const rect =
      stageRef.current?.getBoundingClientRect() ??
      document.querySelector('.react-flow')?.getBoundingClientRect();
    if (rect && rect.width > 0 && rect.height > 0) {
      return screenToFlowPosition({
        x: rect.left + rect.width * 0.5,
        y: rect.top + rect.height * 0.46,
      });
    }
    return screenToFlowPosition({
      x: window.innerWidth * 0.5,
      y: window.innerHeight * 0.46,
    });
  }, [screenToFlowPosition]);

  const focusNodeSmooth = useCallback(
    (nodeId: string) => {
      const curNodes = useCanvasStore.getState().nodes;
      const target = curNodes.find((n) => n.id === nodeId);
      if (!target) return;
      const w =
        target.measured?.width ??
        (target.type === 'groupNode'
          ? Number(target.style?.width ?? 560)
          : (target.data.cardWidth ?? 260));
      const h =
        target.measured?.height ??
        (target.type === 'groupNode'
          ? Number(target.style?.height ?? 340)
          : (target.data.cardHeight ?? 240));
      useRuntimeStore.getState().pulseHighlightNode(nodeId);
      const bottomPadPx = computePureCanvasBottomClearancePx(stageRef.current);
      const dockShiftScreenPx = willSingleNodeOpenBottomParamDock(target, curNodes) ? 90 : 0;
      const effectiveShiftScreenPx = Math.max(bottomPadPx * 0.45, dockShiftScreenPx);
      const shiftFlowY =
        effectiveShiftScreenPx > 0 ? effectiveShiftScreenPx / DEFAULT_CANVAS_ZOOM : 0;
      void setCenter(target.position.x + w / 2, target.position.y + h / 2 + shiftFlowY, {
        zoom: DEFAULT_CANVAS_ZOOM,
        duration: 340,
      });
    },
    [setCenter],
  );

  // Ensure every newly entered / switched canvas starts at a comfortable, non-exaggerated zoom
  useEffect(() => {
    pendingDragArmCleanupRef.current?.();
    pendingDragArmCleanupRef.current = null;
    if (!activeCanvasId) return;
    setPaneMenu(null);
    setWireDropMenu(null);
    setDraftPin(null);
    setDraftPinText('');
    setActiveCommentId(null);
    setEditingCommentId(null);
    setEditingCommentText('');
    setReplyText('');

    const raf = window.requestAnimationFrame(() => {
      const curNodes = useCanvasStore.getState().nodes;
      if (curNodes.length > 0) {
        void fitView({ padding: 0.28, maxZoom: DEFAULT_CANVAS_ZOOM, duration: 0 });
      } else {
        void setViewport({ x: 0, y: 0, zoom: DEFAULT_CANVAS_ZOOM }, { duration: 0 });
      }
    });
    return () => window.cancelAnimationFrame(raf);
  }, [activeCanvasId, fitView, setViewport]);

  // Collect viewport dimensions and actively dragged / edited node IDs for backend soft-locks & placement
  const audioStudioNodeId = useRuntimeStore((s) => s.audioStudioNodeId);
  const effectiveEditingNodeId =
    imageStudioNodeId ||
    videoStudioNodeId ||
    audioStudioNodeId ||
    (fullscreenNodeId && fullscreenStartEdit ? fullscreenNodeId : null) ||
    localEditingNodeId ||
    null;

  const buildPresencePayload = useCallback(
    (extra?: { spotlight?: boolean; activeNodeIdsOverride?: string[] }) => {
      const vp = getViewport();
      const rfRect =
        stageRef.current?.getBoundingClientRect() ??
        document.querySelector('.react-flow')?.getBoundingClientRect();
      const activeSet = new Set<string>(
        extra?.activeNodeIdsOverride ?? draggingNodeIdsRef.current,
      );
      let domFocusedNodeId: string | null = null;
      const activeEl = document.activeElement as HTMLElement | null;
      if (
        activeEl &&
        (activeEl.tagName === 'INPUT' ||
          activeEl.tagName === 'TEXTAREA' ||
          activeEl.isContentEditable)
      ) {
        const nodeEl = activeEl.closest<HTMLElement>('.react-flow__node[data-id]');
        const nid = nodeEl?.dataset.id;
        if (nid) {
          activeSet.add(nid);
          domFocusedNodeId = nid;
        }
      }
      const rt = useRuntimeStore.getState();
      const editingId =
        rt.imageStudioNodeId ||
        rt.videoStudioNodeId ||
        rt.audioStudioNodeId ||
        (rt.fullscreenNodeId && rt.fullscreenStartEdit ? rt.fullscreenNodeId : null) ||
        rt.localEditingNodeId ||
        domFocusedNodeId ||
        null;
      if (editingId) {
        activeSet.add(editingId);
      }
      const editingNode = editingId
        ? useCanvasStore.getState().nodes.find((n) => n.id === editingId)
        : undefined;
      const editingTitle = editingNode ? String(editingNode.data.title || '') || null : null;

      return {
        x: vp.x,
        y: vp.y,
        zoom: vp.zoom,
        viewport_w: Math.round(rfRect?.width ?? window.innerWidth),
        viewport_h: Math.round(rfRect?.height ?? window.innerHeight),
        client_id: getClientId(),
        active_node_ids: Array.from(activeSet),
        editing_node_id: editingId,
        editing_node_title: editingTitle,
        ...(extra?.spotlight ? { spotlight: true } : {}),
      };
    },
    [getViewport],
  );

  const sendTeamPresenceHeartbeat = useCallback(
    (
      canvasId: string,
      extra?: { spotlight?: boolean; activeNodeIdsOverride?: string[] },
    ) => {
      if (!canvasId || useCanvasStore.getState().activeSpaceType !== 'team') return;
      if (typeof document !== 'undefined' && document.hidden && !extra?.spotlight) return;
      void reportCanvasPresenceApi(canvasId, buildPresencePayload(extra))
        .then((res) => {
          if (
            res &&
            Array.isArray(res.collaborators) &&
            useCanvasStore.getState().activeCanvasId === canvasId
          ) {
            setCollaborators(res.collaborators, useAuthStore.getState().user?.id ?? null);
          }
        })
        .catch(() => {});
    },
    [buildPresencePayload, setCollaborators],
  );

  // Debounced immediate heartbeat (150ms) when localEditingNodeId or active studio changes (skips mount duplicate)
  const prevEditingHeartbeatRef = useRef<{ canvasId: string; editingId: string | null }>({
    canvasId: activeCanvasId,
    editingId: effectiveEditingNodeId,
  });
  useEffect(() => {
    const prev = prevEditingHeartbeatRef.current;
    if (prev.canvasId !== activeCanvasId) {
      prevEditingHeartbeatRef.current = {
        canvasId: activeCanvasId,
        editingId: effectiveEditingNodeId,
      };
      return;
    }
    if (prev.editingId === effectiveEditingNodeId) return;
    prevEditingHeartbeatRef.current = {
      canvasId: activeCanvasId,
      editingId: effectiveEditingNodeId,
    };
    if (!activeCanvasId || activeSpaceType !== 'team') return;
    const timer = window.setTimeout(() => {
      sendTeamPresenceHeartbeat(activeCanvasId);
    }, 150);
    return () => window.clearTimeout(timer);
  }, [activeCanvasId, activeSpaceType, effectiveEditingNodeId, sendTeamPresenceHeartbeat]);

  const handleNodeEditorFocusChange = useCallback(() => {
    if (!activeCanvasId || useCanvasStore.getState().activeSpaceType !== 'team') return;
    window.requestAnimationFrame(() => {
      sendTeamPresenceHeartbeat(activeCanvasId);
    });
  }, [activeCanvasId, sendTeamPresenceHeartbeat]);

  // Team Collaborator Presence Heartbeat & Viewport Soft-Lock Sync (`XS-P1-7`):
  // - Disabled on personal canvases & paused when document.hidden
  // - 1x initial GET /presence on mount (and on tab resume), NO 8s GET polling
  useEffect(() => {
    if (!activeCanvasId || activeSpaceType !== 'team') {
      if (useRuntimeStore.getState().collaborators.length > 0) {
        setCollaborators([], useAuthStore.getState().user?.id ?? null);
      }
      return;
    }
    let cancelled = false;
    const fetchInitialPresence = () => {
      if (typeof document !== 'undefined' && document.hidden) return;
      void fetchCanvasPresenceApi(activeCanvasId)
        .then((list) => {
          if (!cancelled && useCanvasStore.getState().activeCanvasId === activeCanvasId) {
            setCollaborators(list, useAuthStore.getState().user?.id ?? null);
          }
        })
        .catch(() => {});
    };
    if (typeof document === 'undefined' || !document.hidden) {
      sendTeamPresenceHeartbeat(activeCanvasId);
      fetchInitialPresence();
    }
    const timer = window.setInterval(() => {
      if (typeof document !== 'undefined' && document.hidden) return;
      sendTeamPresenceHeartbeat(activeCanvasId);
    }, 8000);
    const onVisibilityChange = () => {
      if (typeof document !== 'undefined' && !document.hidden) {
        sendTeamPresenceHeartbeat(activeCanvasId);
        fetchInitialPresence();
      }
    };
    document.addEventListener('visibilitychange', onVisibilityChange);
    return () => {
      cancelled = true;
      window.clearInterval(timer);
      document.removeEventListener('visibilitychange', onVisibilityChange);
    };
  }, [activeCanvasId, activeSpaceType, sendTeamPresenceHeartbeat, setCollaborators]);

  // Smoothly execute programmatic viewport focus requests (from agent.viewport auto-jump or panel chips)
  useEffect(() => {
    if (!viewportFocusRequest) return;
    const targetIds = viewportFocusRequest.nodeIds;
    let raf2 = 0;

    const raf1 = window.requestAnimationFrame(() => {
      raf2 = window.requestAnimationFrame(() => {
        if (targetIds && targetIds.length > 0) {
          const curNodes = useCanvasStore.getState().nodes;
          const existingIds = targetIds.filter((id) => curNodes.some((n) => n.id === id));
          if (existingIds.length > 0) {
            const bottomPadPx = computePureCanvasBottomClearancePx(stageRef.current);
            let dockBottomPadPx = 0;
            if (existingIds.length === 1) {
              const focusedNode = curNodes.find((n) => n.id === existingIds[0]);
              if (willSingleNodeOpenBottomParamDock(focusedNode, curNodes)) {
                const stageH =
                  stageRef.current?.getBoundingClientRect().height || window.innerHeight;
                const topPadPx = Math.round(stageH * 0.12);
                // Asymmetric bottom padding yielding a +90px upward screen-space Y shift for ~220px parameter dock
                dockBottomPadPx = Math.min(
                  Math.round(stageH * 0.54),
                  Math.max(220, topPadPx + 180),
                );
              }
            }
            const effectiveBottomPadPx = Math.max(bottomPadPx, dockBottomPadPx);
            void fitView({
              nodes: existingIds.map((id) => ({ id })),
              includeHiddenNodes: true,
              padding:
                effectiveBottomPadPx > 0
                  ? { top: '12%', right: '14%', left: '14%', bottom: `${effectiveBottomPadPx}px` }
                  : 0.28,
              maxZoom: DEFAULT_CANVAS_ZOOM,
              duration: 420,
            });
          }
        }
        if (useRuntimeStore.getState().viewportFocusRequest === viewportFocusRequest) {
          requestViewportFocus(null);
        }
      });
    });
    return () => {
      window.cancelAnimationFrame(raf1);
      if (raf2) window.cancelAnimationFrame(raf2);
    };
  }, [viewportFocusRequest, requestViewportFocus, fitView]);

  // Auto-dismiss ignored viewport suggestion pill after 16s
  useEffect(() => {
    if (!viewportSuggestion) return;
    const stamped = viewportSuggestion.createdAt;
    const timer = window.setTimeout(() => {
      if (useRuntimeStore.getState().viewportSuggestion?.createdAt === stamped) {
        setViewportSuggestion(null);
      }
    }, 16000);
    return () => window.clearTimeout(timer);
  }, [viewportSuggestion, setViewportSuggestion]);

  const handleSpotlightMe = useCallback(() => {
    if (!activeCanvasId) return;
    sendTeamPresenceHeartbeat(activeCanvasId, { spotlight: true });
    setComposerBanner({
      kind: 'delivered',
      agentText: '已向在线团队成员发送「聚焦我」视角邀请',
    });
  }, [activeCanvasId, sendTeamPresenceHeartbeat, setComposerBanner]);

  useCanvasHotkeys({
    getViewportCenter,
  });

  const handleAutoLayout = useCallback(async () => {
    const stateBefore = useCanvasStore.getState();
    if (!stateBefore.canEditActiveCanvas) return;
    const originCanvasId = stateBefore.activeCanvasId;
    const { nodes: curNodes, edges: curEdges } = stateBefore;
    const laidOut = await layoutGraphWithElk(curNodes, curEdges, 'RIGHT');
    if (originCanvasId && useCanvasStore.getState().activeCanvasId !== originCanvasId) return;
    setGraph(laidOut, curEdges);
    requestAnimationFrame(() =>
      void fitView({ padding: 0.26, maxZoom: DEFAULT_CANVAS_ZOOM, duration: 300 }),
    );
  }, [setGraph, fitView]);

  const isValidCanvasConnection: IsValidConnection<LumenEdge> = useCallback((edgeOrConn) => {
    const srcId = edgeOrConn.source;
    const tgtId = edgeOrConn.target;
    if (!srcId || !tgtId || srcId === tgtId) return false;
    const sess = useRuntimeStore.getState().wireDragSession;
    if (sess) {
      if (sess.handleType === 'source' && sess.anchorNodeId === srcId) {
        return Boolean(sess.eligibilityByNodeId[tgtId]?.ok);
      }
      if (sess.handleType === 'target' && sess.anchorNodeId === tgtId) {
        return Boolean(sess.eligibilityByNodeId[srcId]?.ok);
      }
    }
    const { nodes: curNodes, edges: curEdges } = useCanvasStore.getState();
    return validateCanvasConnection({
      sourceId: srcId,
      targetId: tgtId,
      nodes: curNodes,
      edges: curEdges,
      excludeEdgeId: sess?.excludeEdgeId,
      nodeRuntimeById: useRuntimeStore.getState().nodeRuntime,
    }).ok;
  }, []);

  const handleConnectStart: OnConnectStart = useCallback(
    (event, params) => {
      // `@xyflow/react` invokes `onConnectStart` right after `onReconnectStart`; skip during edge reconnect!
      if (reconnectingEdgeIdRef.current) return;
      markCanvasInteraction();
      pendingDragArmCleanupRef.current?.();
      pendingDragArmCleanupRef.current = null;
      const startCoords = getPointerClientCoords(event);
      connectStartScreenRef.current = startCoords;
      if (
        !params.nodeId ||
        (params.handleType !== 'source' && params.handleType !== 'target')
      ) {
        return;
      }
      const anchorId = params.nodeId;
      const hType = params.handleType;
      // Only activate wire-drag traffic-light session once pointer actually drags >= 6px
      // so a quick click on `+` opens the branch menu cleanly with zero canvas flash!
      const onArmMove = (ev: PointerEvent) => {
        if (
          !startCoords ||
          Math.hypot(ev.clientX - startCoords.x, ev.clientY - startCoords.y) >= 6
        ) {
          window.removeEventListener('pointermove', onArmMove);
          pendingDragArmCleanupRef.current = null;
          setPaneMenu(null);
          setWireDropMenu(null);
          useRuntimeStore
            .getState()
            .setWireDragSession(buildPrecomputedWireDragSession(anchorId, hType));
        }
      };
      window.addEventListener('pointermove', onArmMove, { passive: true });
      pendingDragArmCleanupRef.current = () => {
        window.removeEventListener('pointermove', onArmMove);
      };
    },
    [markCanvasInteraction],
  );

  const handleConnectEnd: OnConnectEnd = useCallback(
    (event, connectionState) => {
      pendingDragArmCleanupRef.current?.();
      pendingDragArmCleanupRef.current = null;
      if (reconnectingEdgeIdRef.current) {
        connectStartScreenRef.current = null;
        return;
      }
      const sess = useRuntimeStore.getState().wireDragSession;
      useRuntimeStore.getState().setWireDragSession(null);
      const startPt = connectStartScreenRef.current;
      connectStartScreenRef.current = null;

      // If pointer moved < 6px, `sess` was never armed (user simply clicked `+` to open branch menu)
      if (!sess || !useCanvasStore.getState().canEditActiveCanvas) return;
      // If React Flow already snapped onto a valid Handle, `onConnect` already ran
      if (connectionState.isValid && connectionState.toNode) return;

      const coords = getPointerClientCoords(event);
      if (!coords) return;

      // 1. Whole-card magnetic snap: dropping anywhere onto a MediaNode card body connects (or shows specific incompat toast!)
      const hitMediaNodeId = findMediaNodeIdAtScreenPoint(coords.x, coords.y);
      if (hitMediaNodeId) {
        if (hitMediaNodeId === sess.anchorNodeId) return;
        const conn: Connection =
          sess.handleType === 'source'
            ? {
                source: sess.anchorNodeId,
                target: hitMediaNodeId,
                sourceHandle: null,
                targetHandle: null,
              }
            : {
                source: hitMediaNodeId,
                target: sess.anchorNodeId,
                sourceHandle: null,
                targetHandle: null,
              };
        useCanvasStore.getState().onConnect(conn);
        return;
      }

      // 2. Dropped onto empty canvas (require >= 24px intentional drag): open compatible quick-create & auto-connect menu
      if (startPt && Math.hypot(coords.x - startPt.x, coords.y - startPt.y) < 24) {
        return;
      }
      const anchorNode = useCanvasStore
        .getState()
        .nodes.find((n) => n.id === sess.anchorNodeId);
      if (!anchorNode || anchorNode.type !== 'mediaNode') return;

      const direction = sess.handleType === 'source' ? 'downstream' : 'upstream';
      const candidates = getCompatibleDropCreateCandidates(
        anchorNode,
        direction,
        useRuntimeStore.getState().providerStatus,
      );
      if (candidates.length === 0) return;

      const flowPos = screenToFlowPosition({ x: coords.x, y: coords.y });
      lastWireDropOpenedAtRef.current = performance.now();
      setWireDropMenu({
        screenX: coords.x,
        screenY: coords.y,
        flowX: flowPos.x,
        flowY: flowPos.y,
        anchorNodeId: anchorNode.id,
        anchorTitle: anchorNode.data.title || anchorNode.data.modality,
        direction,
        candidates,
      });
    },
    [screenToFlowPosition],
  );

  const handleReconnectStart = useCallback(
    (_event: MouseEvent, edge: LumenEdge, handleType: 'source' | 'target') => {
      markCanvasInteraction();
      pendingDragArmCleanupRef.current?.();
      pendingDragArmCleanupRef.current = null;
      reconnectingEdgeIdRef.current = edge.id;
      reconnectHandledRef.current = false;
      setPaneMenu(null);
      setWireDropMenu(null);
      // In `@xyflow/react` v12 `EdgeUpdateAnchors`, `handleType` is ALREADY `oppositeHandle.type`
      // (i.e. `'source'` when dragging the target arrowhead while `edge.source` stays fixed!).
      const fixedAnchorId = handleType === 'source' ? edge.source : edge.target;
      const fixedHandleType: 'source' | 'target' = handleType === 'source' ? 'source' : 'target';
      useRuntimeStore
        .getState()
        .setWireDragSession(
          buildPrecomputedWireDragSession(fixedAnchorId, fixedHandleType, edge.id),
        );
    },
    [markCanvasInteraction],
  );

  const handleReconnect: OnReconnect<LumenEdge> = useCallback((oldEdge, newConnection) => {
    reconnectHandledRef.current = true;
    useCanvasStore.getState().reconnectEdge(oldEdge, newConnection);
  }, []);

  const handleReconnectEnd = useCallback(
    (
      event: globalThis.MouseEvent | TouchEvent,
      edge: LumenEdge,
      handleType: 'source' | 'target',
    ) => {
      reconnectingEdgeIdRef.current = null;
      useRuntimeStore.getState().setWireDragSession(null);
      if (reconnectHandledRef.current) {
        reconnectHandledRef.current = false;
        return;
      }
      const coords = getPointerClientCoords(event);
      if (!coords) return;
      const hitMediaNodeId = findMediaNodeIdAtScreenPoint(coords.x, coords.y);
      const fixedAnchorId = handleType === 'source' ? edge.source : edge.target;
      if (hitMediaNodeId && hitMediaNodeId !== fixedAnchorId) {
        const nextConn: Connection =
          handleType === 'source'
            ? {
                source: edge.source,
                target: hitMediaNodeId,
                sourceHandle: edge.sourceHandle ?? null,
                targetHandle: null,
              }
            : {
                source: hitMediaNodeId,
                target: edge.target,
                sourceHandle: null,
                targetHandle: edge.targetHandle ?? null,
              };
        if (nextConn.source === edge.source && nextConn.target === edge.target) {
          return;
        }
        useCanvasStore.getState().reconnectEdge(edge, nextConn);
      }
    },
    [],
  );

  const handlePaneClick = useCallback(
    (e: MouseEvent) => {
      setPaneMenu(null);
      if (performance.now() - lastWireDropOpenedAtRef.current > 180) {
        setWireDropMenu(null);
      }
      setActiveCommentId(null);
      const flowPos = screenToFlowPosition({ x: e.clientX, y: e.clientY });
      const rt = useRuntimeStore.getState();

      if (rt.canvasToolMode === 'comment' && useCanvasStore.getState().canEditActiveCanvas) {
        setDraftPin({
          flowX: flowPos.x,
          flowY: flowPos.y,
          screenX: e.clientX,
          screenY: e.clientY,
          nodeId: null,
          nodeTitle: null,
        });
        setDraftPinText('');
      }
    },
    [screenToFlowPosition],
  );

  const handleNodeClick = useCallback(
    (e: MouseEvent, node: LumenNode) => {
      const rt = useRuntimeStore.getState();
      if (
        rt.canvasToolMode !== 'comment' &&
        !rt.refPickSession &&
        !e.shiftKey &&
        !e.metaKey &&
        !e.ctrlKey &&
        node.type !== 'groupNode'
      ) {
        rt.includeSelectedNodeId(node.id);
      }
      if (rt.canvasToolMode !== 'comment' || !useCanvasStore.getState().canEditActiveCanvas) {
        return;
      }
      e.preventDefault();
      e.stopPropagation();
      setPaneMenu(null);
      setActiveCommentId(null);
      const flowPos = screenToFlowPosition({ x: e.clientX, y: e.clientY });
      const rawTitle =
        typeof node.data?.title === 'string' && node.data.title.trim()
          ? node.data.title.trim()
          : node.type === 'groupNode'
            ? '分组'
            : '节点';
      setDraftPin({
        flowX: flowPos.x,
        flowY: flowPos.y,
        screenX: e.clientX,
        screenY: e.clientY,
        nodeId: node.id,
        nodeTitle: rawTitle,
      });
      setDraftPinText('');
    },
    [screenToFlowPosition],
  );

  // Right-click blank canvas opens node & tool creation menu
  const handlePaneContextMenu = useCallback(
    (e: MouseEvent | globalThis.MouseEvent) => {
      e.preventDefault();
      if (
        !useCanvasStore.getState().canEditActiveCanvas ||
        useRuntimeStore.getState().refPickSession
      ) {
        return;
      }
      const flowPos = screenToFlowPosition({ x: e.clientX, y: e.clientY });
      setPaneMenu({
        screenX: e.clientX,
        screenY: e.clientY,
        flowX: flowPos.x,
        flowY: flowPos.y,
      });
    },
    [screenToFlowPosition],
  );

  const handleNodeDragStart: OnNodeDrag<LumenNode> = useCallback(
    (_e, draggedNode, draggedNodes) => {
      markCanvasInteraction();
      setIsDragging(true);
      const ids = Array.from(
        new Set([draggedNode.id, ...(draggedNodes ?? []).map((n) => n.id)]),
      );
      draggingNodeIdsRef.current = ids;
      if (activeCanvasId) {
        sendTeamPresenceHeartbeat(activeCanvasId, { activeNodeIdsOverride: ids });
      }
    },
    [activeCanvasId, sendTeamPresenceHeartbeat],
  );

  const handleNodeDragStop: OnNodeDrag<LumenNode> = useCallback(
    (_e, draggedNode, draggedNodes) => {
      markCanvasInteraction();
      setIsDragging(false);
      draggingNodeIdsRef.current = [];
      if (activeCanvasId) {
        sendTeamPresenceHeartbeat(activeCanvasId, { activeNodeIdsOverride: [] });
      }
      const curNodes = useCanvasStore.getState().nodes;
      const effectiveDragged = curNodes.find((n) => n.id === draggedNode.id) ?? draggedNode;
      const geometryUpdates: Array<{ id: string; position_x: number; position_y: number }> = [];
      const persisted = new Set<string>();

      const queuePosition = (nd: LumenNode) => {
        if (persisted.has(nd.id)) return;
        persisted.add(nd.id);
        geometryUpdates.push({
          id: nd.id,
          position_x: nd.position.x,
          position_y: nd.position.y,
        });
      };

      if (draggedNode.type === 'groupNode') {
        queuePosition(effectiveDragged);
        for (const mid of draggedNode.data.memberNodeIds ?? []) {
          const mn = curNodes.find((n) => n.id === mid);
          if (mn) queuePosition(mn);
        }
        if (geometryUpdates.length > 0) {
          batchPersistNodeGeometry(geometryUpdates);
        }
        return;
      }

      const list = draggedNodes.length > 0 ? draggedNodes : [draggedNode];
      for (const dn of list) {
        const latest = curNodes.find((n) => n.id === dn.id) ?? dn;
        queuePosition(latest);
        if (latest.type === 'groupNode') {
          for (const mid of latest.data.memberNodeIds ?? []) {
            const mn = curNodes.find((n) => n.id === mid);
            if (mn) queuePosition(mn);
          }
        }
      }
      if (geometryUpdates.length > 0) {
        batchPersistNodeGeometry(geometryUpdates);
      }
    },
    [activeCanvasId, sendTeamPresenceHeartbeat, batchPersistNodeGeometry],
  );

  const handleSelectionDragStart: SelectionDragHandler<LumenNode> = useCallback(
    (_e, draggedNodes) => {
      markCanvasInteraction();
      setIsDragging(true);
      const ids = (draggedNodes ?? []).map((n) => n.id);
      draggingNodeIdsRef.current = ids;
      if (activeCanvasId) {
        sendTeamPresenceHeartbeat(activeCanvasId, { activeNodeIdsOverride: ids });
      }
    },
    [activeCanvasId, sendTeamPresenceHeartbeat],
  );

  const handleSelectionDragStop: SelectionDragHandler<LumenNode> = useCallback(
    (_e, draggedNodes) => {
      markCanvasInteraction();
      setIsDragging(false);
      draggingNodeIdsRef.current = [];
      if (activeCanvasId) {
        sendTeamPresenceHeartbeat(activeCanvasId, { activeNodeIdsOverride: [] });
      }
      const curNodes = useCanvasStore.getState().nodes;
      const geometryUpdates: Array<{ id: string; position_x: number; position_y: number }> = [];
      const persisted = new Set<string>();
      const queuePosition = (nd: LumenNode) => {
        if (persisted.has(nd.id)) return;
        persisted.add(nd.id);
        geometryUpdates.push({
          id: nd.id,
          position_x: nd.position.x,
          position_y: nd.position.y,
        });
      };
      for (const dn of draggedNodes) {
        const latest = curNodes.find((n) => n.id === dn.id) ?? dn;
        queuePosition(latest);
        if (latest.type === 'groupNode') {
          for (const mid of latest.data.memberNodeIds ?? []) {
            const mn = curNodes.find((n) => n.id === mid);
            if (mn) queuePosition(mn);
          }
        }
      }
      if (geometryUpdates.length > 0) {
        batchPersistNodeGeometry(geometryUpdates);
      }
    },
    [activeCanvasId, sendTeamPresenceHeartbeat, batchPersistNodeGeometry],
  );

  const handleSelectionContextMenu = useCallback((e: MouseEvent) => {
    e.preventDefault();
    e.stopPropagation();
    setPaneMenu(null);
  }, []);

  // Drag local files directly onto the canvas
  const handleDropOnCanvas = async (e: DragEvent<HTMLElement>) => {
    const stateBefore = useCanvasStore.getState();
    if (!stateBefore.canEditActiveCanvas) return;
    const originCanvasId = stateBefore.activeCanvasId;
    const files = Array.from(e.dataTransfer.files ?? []);
    if (files.length === 0) return;
    e.preventDefault();
    const basePos = screenToFlowPosition({ x: e.clientX, y: e.clientY });

    for (let idx = 0; idx < files.length; idx += 1) {
      if (originCanvasId && useCanvasStore.getState().activeCanvasId !== originCanvasId) return;
      const file = files[idx];
      const check = validateMediaUploadFile(file);
      if (!check.ok) {
        setComposerBanner({ kind: 'error', text: check.error || '文件校验未通过' });
        continue;
      }
      try {
        const uploaded = await uploadAssetFile(file, resolveActiveCanvasUploadSpace());
        if (originCanvasId && useCanvasStore.getState().activeCanvasId !== originCanvasId) return;
        const nid = addNode(
          check.modality,
          { x: basePos.x + idx * 48, y: basePos.y + idx * 48 },
          {
            title: file.name.slice(0, 32),
            executionMode: 'manual',
            params: { is_uploaded: true, source: 'upload' },
            output: buildUploadedNodeOutput(uploaded, {
              file,
              mimeType: file.type || undefined,
              prompt: `拖入上传: ${file.name}`,
            }),
          },
        );
        if (nid) {
          setNodeRuntime(nid, { status: 'done', progress: 100 });
        }
      } catch (err) {
        if (originCanvasId && useCanvasStore.getState().activeCanvasId !== originCanvasId) return;
        setComposerBanner({
          kind: 'error',
          text: err instanceof Error ? err.message : '上传文件失败',
        });
      }
    }
  };

  const handleSubmitPin = async (sendToAgent: boolean) => {
    if (submittingPinRef.current) return;
    const stateBefore = useCanvasStore.getState();
    if (!stateBefore.canEditActiveCanvas) {
      setDraftPin(null);
      setDraftPinText('');
      return;
    }
    const originCanvasId = stateBefore.activeCanvasId || activeCanvasId;
    if (!draftPin || !originCanvasId) return;
    const pinSnapshot = draftPin;
    const clean = draftPinText.trim().slice(0, 200);
    const commentText = clean || '审片评论';

    submittingPinRef.current = true;
    setSubmittingPinMode(sendToAgent ? 'agent' : 'comment');
    let createdPin: CanvasCommentItem;
    try {
      const res = await createCanvasCommentApi(originCanvasId, {
        text: commentText,
        node_id: pinSnapshot.nodeId ?? null,
        x: Math.round(pinSnapshot.flowX),
        y: Math.round(pinSnapshot.flowY),
      });
      if (useCanvasStore.getState().activeCanvasId !== originCanvasId) return;
      createdPin = res.comment
        ? { ...res.comment, kind: 'comment' }
        : {
            id: `cmt_${Date.now()}`,
            x: Math.round(pinSnapshot.flowX),
            y: Math.round(pinSnapshot.flowY),
            text: commentText,
            node_id: pinSnapshot.nodeId ?? null,
            author: user?.nickname || user?.username || '我',
            author_id: user?.id,
            created_at: new Date().toISOString(),
            kind: 'comment',
            resolved: false,
            replies: [],
          };
      if (Array.isArray(res.items)) {
        setServerComments(res.items);
      } else {
        const prevComments = useCanvasStore.getState().canvasSettings.comments ?? [];
        setServerComments([...prevComments, createdPin]);
      }

      setDraftPin(null);
      setDraftPinText('');
      setCanvasToolMode('select');
    } catch (err) {
      if (useCanvasStore.getState().activeCanvasId === originCanvasId) {
        useRuntimeStore
          .getState()
          .showToast(err instanceof Error ? err.message : '发布画布评论失败', 'warning');
      }
      return;
    } finally {
      submittingPinRef.current = false;
      setSubmittingPinMode(null);
    }

    if (sendToAgent) {
      await dispatchCommentsToAgent({
        comments: [createdPin],
        includeSelectedNodesWhenUnlinked: true,
        scopeLabel: createdPin.node_id ? '节点' : '画布',
      });
    }
  };

  const handleAddCommentReply = async (cmtId: string) => {
    if (submittingReplyRef.current) return;
    const stateBefore = useCanvasStore.getState();
    const originCanvasId = stateBefore.activeCanvasId || activeCanvasId;
    if (!stateBefore.canEditActiveCanvas || !originCanvasId) return;
    const clean = replyText.trim().slice(0, 200);
    if (!clean) return;
    submittingReplyRef.current = true;
    setSubmittingReply(true);
    try {
      const res = await replyCanvasCommentApi(originCanvasId, cmtId, clean);
      if (useCanvasStore.getState().activeCanvasId !== originCanvasId) return;
      if (Array.isArray(res.items)) {
        setServerComments(res.items);
      } else {
        const prev = useCanvasStore.getState().canvasSettings.comments ?? [];
        setServerComments(
          prev.map((c) =>
            c.id === cmtId
              ? (res.comment ?? {
                  ...c,
                  replies: [
                    ...(c.replies ?? []),
                    {
                      id: `rep_${Date.now()}`,
                      author: user?.nickname || user?.username || '我',
                      author_id: user?.id,
                      text: clean,
                      created_at: new Date().toISOString(),
                    },
                  ],
                })
              : c,
          ),
        );
      }
      setReplyText('');
    } catch (err) {
      if (useCanvasStore.getState().activeCanvasId === originCanvasId) {
        useRuntimeStore
          .getState()
          .showToast(err instanceof Error ? err.message : '回复评论失败', 'warning');
      }
    } finally {
      submittingReplyRef.current = false;
      setSubmittingReply(false);
    }
  };

  const handleSaveEditedComment = async (cmtId: string) => {
    const stateBefore = useCanvasStore.getState();
    const originCanvasId = stateBefore.activeCanvasId || activeCanvasId;
    if (!stateBefore.canEditActiveCanvas || !originCanvasId) {
      setEditingCommentId(null);
      return;
    }
    const clean = editingCommentText.trim().slice(0, 200);
    setEditingCommentId(null);
    if (!clean) return;
    try {
      const res = await updateCanvasCommentApi(originCanvasId, cmtId, { text: clean });
      if (useCanvasStore.getState().activeCanvasId !== originCanvasId) return;
      if (Array.isArray(res.items)) {
        setServerComments(res.items);
      } else if (res.comment) {
        const prev = useCanvasStore.getState().canvasSettings.comments ?? [];
        setServerComments(prev.map((c) => (c.id === cmtId ? res.comment! : c)));
      } else {
        const prev = useCanvasStore.getState().canvasSettings.comments ?? [];
        setServerComments(prev.map((c) => (c.id === cmtId ? { ...c, text: clean } : c)));
      }
    } catch (err) {
      if (useCanvasStore.getState().activeCanvasId === originCanvasId) {
        useRuntimeStore
          .getState()
          .showToast(err instanceof Error ? err.message : '保存评论修改失败', 'warning');
      }
    }
  };

  const handleToggleCommentResolved = async (cmt: CanvasCommentItem) => {
    const stateBefore = useCanvasStore.getState();
    const originCanvasId = stateBefore.activeCanvasId || activeCanvasId;
    if (!stateBefore.canEditActiveCanvas || !originCanvasId || togglingCommentResolve) return;
    const nextResolved = !cmt.resolved;
    setTogglingCommentResolve(true);
    try {
      const res = await updateCanvasCommentApi(originCanvasId, cmt.id, {
        resolved: nextResolved,
      });
      if (useCanvasStore.getState().activeCanvasId !== originCanvasId) return;
      if (Array.isArray(res.items)) {
        setServerComments(res.items);
      } else if (res.comment) {
        const prev = useCanvasStore.getState().canvasSettings.comments ?? [];
        setServerComments(prev.map((c) => (c.id === cmt.id ? res.comment! : c)));
      } else {
        const prev = useCanvasStore.getState().canvasSettings.comments ?? [];
        setServerComments(
          prev.map((c) => (c.id === cmt.id ? { ...c, resolved: nextResolved } : c)),
        );
      }
      useRuntimeStore
        .getState()
        .showToast(nextResolved ? '评论已标记为已解决' : '评论已重新打开', 'info');
    } catch (err) {
      if (useCanvasStore.getState().activeCanvasId === originCanvasId) {
        useRuntimeStore
          .getState()
          .showToast(err instanceof Error ? err.message : '更新评论状态失败', 'warning');
      }
    } finally {
      setTogglingCommentResolve(false);
    }
  };

  const handleSendCommentToAgent = (cmt: CanvasCommentItem) => {
    if (!cmt?.id || sendingCommentRef.current.has(cmt.id)) return;
    sendingCommentRef.current.add(cmt.id);
    setActiveCommentId(null);
    void dispatchCommentsToAgent({
      comments: [cmt],
      includeSelectedNodesWhenUnlinked: true,
      scopeLabel: cmt.node_id ? '节点' : '画布',
      onFinish: () => {
        sendingCommentRef.current.delete(cmt.id);
      },
    }).finally(() => {
      sendingCommentRef.current.delete(cmt.id);
    });
  };

  const handleDeleteComment = async (cid: string) => {
    const stateBefore = useCanvasStore.getState();
    const originCanvasId = stateBefore.activeCanvasId || activeCanvasId;
    if (!stateBefore.canEditActiveCanvas || !originCanvasId) return;
    try {
      const res = await deleteCanvasCommentApi(originCanvasId, cid);
      if (useCanvasStore.getState().activeCanvasId !== originCanvasId) return;
      if (Array.isArray(res.items)) {
        setServerComments(res.items);
      } else {
        const prev = useCanvasStore.getState().canvasSettings.comments ?? [];
        setServerComments(prev.filter((c) => c.id !== cid));
      }
      setActiveCommentId((cur) => (cur === cid ? null : cur));
    } catch (err) {
      if (useCanvasStore.getState().activeCanvasId === originCanvasId) {
        useRuntimeStore
          .getState()
          .showToast(err instanceof Error ? err.message : '删除评论失败', 'warning');
      }
    }
  };

  const clampFixedLeftToStage = (rawX: number, menuWidth: number) => {
    const rect = stageRef.current?.getBoundingClientRect();
    const minLeft = (rect ? rect.left : 0) + 64;
    const maxLeft = Math.max(
      minLeft,
      (rect ? rect.right : window.innerWidth) - menuWidth - 12,
    );
    return Math.max(minLeft, Math.min(rawX, maxLeft));
  };

  const clampFixedTopToStage = (rawY: number, menuHeight: number) => {
    const rect = stageRef.current?.getBoundingClientRect();
    const minTop = (rect ? rect.top : 0) + 56;
    const maxTop = Math.max(
      minTop,
      (rect ? rect.bottom : window.innerHeight) - menuHeight - 12,
    );
    return Math.max(minTop, Math.min(rawY, maxTop));
  };

  const onAutoLayout = useCallback(() => {
    void handleAutoLayout();
  }, [handleAutoLayout]);

  const providerStatus = useRuntimeStore((s) => s.providerStatus);
  const openSettingsModal = useRuntimeStore((s) => s.openSettingsModal);
  const agentModel = usePreferencesStore((s) => s.agentModel);
  const snapToGrid = Boolean(canvasSettings.snap_to_grid);
  const savedComments = canvasSettings.comments ?? [];
  const activeComment = savedComments.find((c) => c.id === activeCommentId) ?? null;

  return (
    <main
      ref={stageRef}
      onDragOver={(e) => {
        if (canEditActiveCanvas && e.dataTransfer.types.includes('Files')) e.preventDefault();
      }}
      onDrop={(e) => void handleDropOnCanvas(e)}
      className={`relative h-full min-w-0 flex-1 overflow-hidden bg-canvas ${
        canvasToolMode !== 'select' ? 'cursor-crosshair' : ''
      } ${isDragging ? 'lumen-canvas-dragging' : ''} ${
        hasMultiSelect ? 'lumen-multi-selected' : ''
      }`}
    >
      {/* Top Bar */}
      <CanvasTopBar
        onFocusNode={focusNodeSmooth}
        onSpotlightMe={handleSpotlightMe}
      />

      {/* Left Vertical Creation Rail */}
      <CanvasCreationRail
        getViewportCenter={getViewportCenter}
        onFocusNode={focusNodeSmooth}
      />

      {/* Multi-Select Floating Toolbar */}
      <MultiSelectToolbar isDragging={isDragging} />

      {/* Team Viewport Following / Spotlight Banners (isolated presence subscriber) */}
      <CollaboratorPresenceOverlay />

      {/* Comment Tool Mode Indicator */}
      {canEditActiveCanvas && canvasToolMode === 'comment' && (
        <div
          style={{ zIndex: LAYERS.CANVAS_FLOATING }}
          className="lumen-anim-popover pointer-events-auto absolute top-14 left-1/2 flex -translate-x-1/2 items-center gap-2 rounded-[8px] border border-accent/35 bg-elevated/95 px-3 py-1.5 text-[12px] font-medium text-fg shadow-lm-md backdrop-blur-md"
        >
          <MessageCircle className="h-3.5 w-3.5 text-accent" />
          <span>评论模式：点击节点或空白处添加评论</span>
          <IconButton
            size="xs"
            aria-label="退出评论模式"
            onClick={() => setCanvasToolMode('select')}
          >
            <X className="h-3.5 w-3.5" />
          </IconButton>
        </div>
      )}

      {/* Empty Canvas Read-Only / Missing BYOK Notice (No redundant center tutorial box) */}
      {isCanvasEmpty &&
        canvasToolMode === 'select' &&
        (!canEditActiveCanvas ||
          (providerStatus.loaded && !isAgentProviderConfigured(agentModel, providerStatus))) && (
          <div className="pointer-events-none absolute inset-0 z-10 flex flex-col items-center justify-center px-6 pb-12 select-none">
            {!canEditActiveCanvas ? (
              <div className="pointer-events-auto rounded-[10px] border border-line bg-panel/90 px-4 py-2.5 text-[12px] text-fg-faint shadow-lm-sm backdrop-blur-sm">
                当前画布暂无节点（只读浏览模式）
              </div>
            ) : (
              <div className="pointer-events-auto inline-flex flex-wrap items-center justify-center gap-2 rounded-[10px] border border-warn/30 bg-panel/90 px-3.5 py-2 text-[12px] font-medium text-warn shadow-lm-sm backdrop-blur-sm">
                <Sparkles className="h-3.5 w-3.5 shrink-0" />
                <span>
                  {isVolcengineAgentModel(agentModel)
                    ? '尚未配置火山方舟 API Key'
                    : '尚未配置 DeepSeek API Key'}
                </span>
                <button
                  type="button"
                  onClick={() => openSettingsModal(true, 'providers')}
                  className="font-semibold underline underline-offset-2 hover:opacity-85 cursor-pointer"
                >
                  配置 API Key →
                </button>
              </div>
            )}
          </div>
        )}

      {/* Isolated Infinite React Flow Canvas */}
      <FlowStage
        stageRef={stageRef}
        canEdit={canEditActiveCanvas}
        snapToGrid={snapToGrid}
        selectionOnDrag={canvasToolMode === 'select'}
        resolvedTheme={resolvedTheme}
        isDark={isDark}
        minimapVisible={minimapVisible}
        isValidConnection={isValidCanvasConnection}
        onConnectStart={handleConnectStart}
        onConnectEnd={handleConnectEnd}
        onReconnect={handleReconnect}
        onReconnectStart={handleReconnectStart}
        onReconnectEnd={handleReconnectEnd}
        onPaneClick={handlePaneClick}
        onPaneContextMenu={handlePaneContextMenu}
        onNodeClick={handleNodeClick}
        onNodeDragStart={handleNodeDragStart}
        onNodeDragStop={handleNodeDragStop}
        onSelectionDragStart={handleSelectionDragStart}
        onSelectionDragStop={handleSelectionDragStop}
        onSelectionContextMenu={handleSelectionContextMenu}
        onNodeEditorFocusChange={handleNodeEditorFocusChange}
      />

      <WireDragCursorFeedback />

      {/* Saved Comment Pins & Threaded Discussion Popover (shifted to left-16 clearing CanvasCreationRail) */}
      {savedComments.length > 0 && (
        <div
          data-canvas-popover="true"
          style={{ zIndex: activeComment ? LAYERS.INLINE_POPOVER : LAYERS.CANVAS_CHROME }}
          className="pointer-events-auto absolute top-14 left-16 flex max-w-[280px] flex-col gap-1.5"
        >
          {[
            ...savedComments.filter((c) => !c.resolved).slice(-5),
            ...savedComments.filter((c) => c.resolved).slice(-5),
          ]
            .slice(0, 5)
            .map((cmt) => (
              <div
                key={cmt.id}
                onClick={() => {
                  if (cmt.node_id) {
                    focusNodeSmooth(cmt.node_id);
                  } else if (cmt.x !== 0 || cmt.y !== 0) {
                    void setCenter(cmt.x, cmt.y, { zoom: 1.05, duration: 280 });
                  }
                  setActiveCommentId((cur) => (cur === cmt.id ? null : cmt.id));
                }}
                className={`group flex items-center justify-between gap-2 rounded-[8px] border bg-elevated/95 px-2.5 py-1.5 text-[12px] shadow-lm-sm backdrop-blur-md hover:border-line-strong cursor-pointer ${
                  cmt.resolved
                    ? 'border-line/70 text-fg-faint opacity-75'
                    : 'border-line text-fg'
                }`}
              >
                <div className="flex min-w-0 items-center gap-1.5 truncate">
                  {cmt.resolved && (
                    <CheckCircle2 className="h-3.5 w-3.5 shrink-0 text-ok" />
                  )}
                  <div className="min-w-0 truncate">
                    <span className="font-medium text-fg">{cmt.author}：</span>
                    <span className={cmt.resolved ? 'line-through text-fg-faint' : 'text-fg-muted'}>
                      {cmt.text}
                    </span>
                    {(cmt.replies?.length ?? 0) > 0 && (
                      <span className="ml-1 text-[11px] text-fg-faint tabular-nums">
                        ({cmt.replies!.length} 回复)
                      </span>
                    )}
                  </div>
                </div>
                <MoreHorizontal className="h-3.5 w-3.5 shrink-0 text-fg-faint" />
              </div>
            ))}

          {activeComment && (
            <div className="lumen-anim-popover-tl mt-1 w-72 rounded-[12px] border border-line-strong bg-elevated p-3 text-[12px] text-fg shadow-lm-lg">
              <div className="flex items-center justify-between border-b border-line pb-2">
                <div className="flex items-center gap-2 min-w-0">
                  <Avatar
                    src={
                      activeComment.author_id && activeComment.author_id === user?.id
                        ? (user?.avatar_url ?? activeComment.author_avatar_url)
                        : activeComment.author_avatar_url
                    }
                    name={activeComment.author}
                    seed={activeComment.author_id || activeComment.author}
                    size={20}
                  />
                  <span className="truncate font-medium text-fg">{activeComment.author}</span>
                  {activeComment.resolved && (
                    <Badge tone="ok" className="shrink-0">
                      已解决
                    </Badge>
                  )}
                </div>
                <div className="flex items-center gap-0.5">
                  {canEditActiveCanvas && (
                    <IconButton
                      size="xs"
                      title={activeComment.resolved ? '重新打开评论' : '标记为已解决'}
                      disabled={togglingCommentResolve}
                      onClick={() => void handleToggleCommentResolved(activeComment)}
                    >
                      {activeComment.resolved ? (
                        <RotateCcw className="h-3 w-3" />
                      ) : (
                        <CheckCircle2 className="h-3 w-3 text-ok" />
                      )}
                    </IconButton>
                  )}
                  {canEditActiveCanvas &&
                    (!activeComment.author_id || activeComment.author_id === user?.id) && (
                      <>
                        <IconButton
                          size="xs"
                          title="编辑评论"
                          onClick={() => {
                            setEditingCommentId(activeComment.id);
                            setEditingCommentText(activeComment.text);
                          }}
                        >
                          <Pencil className="h-3 w-3" />
                        </IconButton>
                        <IconButton
                          size="xs"
                          tone="danger"
                          title="删除评论"
                          onClick={() => void handleDeleteComment(activeComment.id)}
                        >
                          <Trash2 className="h-3 w-3" />
                        </IconButton>
                      </>
                    )}
                  <IconButton
                    size="xs"
                    aria-label="关闭讨论"
                    onClick={() => setActiveCommentId(null)}
                  >
                    <X className="h-3.5 w-3.5" />
                  </IconButton>
                </div>
              </div>

              {activeComment.node_id && (() => {
                const linkedNode = useCanvasStore
                  .getState()
                  .nodes.find((n) => n.id === activeComment.node_id);
                if (!linkedNode) return null;
                const linkedTitle =
                  typeof linkedNode.data?.title === 'string' && linkedNode.data.title.trim()
                    ? linkedNode.data.title.trim()
                    : '关联节点';
                return (
                  <button
                    type="button"
                    onClick={() => focusNodeSmooth(linkedNode.id)}
                    className="mt-2 inline-flex max-w-full items-center gap-1 rounded-[6px] border border-line bg-control px-2 py-0.5 text-[11px] text-fg-muted transition-colors hover:border-accent/45 hover:text-fg cursor-pointer"
                  >
                    <Link2 className="h-3 w-3 shrink-0 text-accent" />
                    <span className="truncate">{linkedTitle}</span>
                  </button>
                );
              })()}

              {canEditActiveCanvas && editingCommentId === activeComment.id ? (
                <div className="mt-2 space-y-1.5">
                  <textarea
                    rows={2}
                    maxLength={200}
                    value={editingCommentText}
                    onChange={(e) => setEditingCommentText(e.target.value)}
                    className="w-full resize-none rounded-[8px] border border-line bg-control p-2 text-[12px] text-fg outline-none focus:border-accent focus:bg-panel"
                  />
                  <div className="flex justify-end gap-1.5">
                    <Button
                      size="sm"
                      variant="ghost"
                      onClick={() => setEditingCommentId(null)}
                    >
                      取消
                    </Button>
                    <Button
                      size="sm"
                      variant="primary"
                      onClick={() => void handleSaveEditedComment(activeComment.id)}
                    >
                      保存
                    </Button>
                  </div>
                </div>
              ) : (
                <p className="mt-2 whitespace-pre-wrap leading-relaxed text-fg">
                  {activeComment.text}
                </p>
              )}

              {(activeComment.replies?.length ?? 0) > 0 && (
                <div className="mt-2 max-h-32 space-y-1.5 overflow-y-auto border-t border-line pt-2">
                  {activeComment.replies!.map((rep) => (
                    <div
                      key={rep.id}
                      className="rounded-[8px] bg-control px-2.5 py-1.5 text-[11px]"
                    >
                      <span className="font-medium text-fg">{rep.author}：</span>
                      <span className="whitespace-pre-wrap text-fg-muted">{rep.text}</span>
                    </div>
                  ))}
                </div>
              )}

              {canEditActiveCanvas && (
                <div className="mt-2.5 space-y-2">
                  <div className="flex gap-1.5">
                    <input
                      type="text"
                      maxLength={200}
                      value={replyText}
                      disabled={submittingReply}
                      onChange={(e) => setReplyText(e.target.value)}
                      onKeyDown={(e) => {
                        if (e.nativeEvent.isComposing || e.keyCode === 229) return;
                        if (e.key === 'Enter') {
                          e.preventDefault();
                          if (submittingReplyRef.current) return;
                          void handleAddCommentReply(activeComment.id);
                        }
                      }}
                      placeholder="回复讨论（Enter 发送）…"
                      className="h-7 flex-1 rounded-[8px] border border-line bg-control px-2.5 text-[12px] text-fg placeholder:text-fg-faint outline-none focus:border-accent focus:bg-panel disabled:opacity-60"
                    />
                    <Button
                      size="sm"
                      variant="secondary"
                      loading={submittingReply}
                      disabled={submittingReply || !replyText.trim()}
                      onClick={() => void handleAddCommentReply(activeComment.id)}
                    >
                      回复
                    </Button>
                  </div>
                  <div className="flex items-center justify-between gap-1.5 border-t border-line pt-2">
                    <Button
                      size="sm"
                      variant="ghost"
                      disabled={togglingCommentResolve}
                      icon={
                        activeComment.resolved ? (
                          <RotateCcw className="h-3 w-3" />
                        ) : (
                          <CheckCircle2 className="h-3 w-3 text-ok" />
                        )
                      }
                      onClick={() => void handleToggleCommentResolved(activeComment)}
                    >
                      {activeComment.resolved ? '重新打开' : '标记已解决'}
                    </Button>
                    {!activeComment.resolved && (
                      <Button
                        size="sm"
                        variant="primary"
                        icon={<Sparkles className="h-3 w-3" />}
                        onClick={() => handleSendCommentToAgent(activeComment)}
                      >
                        交给 Agent
                      </Button>
                    )}
                  </div>
                </div>
              )}
            </div>
          )}
        </div>
      )}

      {/* Drop-Wire-on-Empty-Canvas Compatible Create & Auto-Connect Popover */}
      {canEditActiveCanvas &&
        wireDropMenu &&
        typeof document !== 'undefined' &&
        createPortal(
          <div
            data-canvas-popover="true"
            style={{
              zIndex: LAYERS.CONTEXT_PORTAL,
              left: clampFixedLeftToStage(wireDropMenu.screenX, 216),
              top: clampFixedTopToStage(
                wireDropMenu.screenY,
                44 + wireDropMenu.candidates.length * 34,
              ),
            }}
            className="lumen-anim-popover-tl fixed w-[216px] rounded-[12px] border border-line-strong bg-elevated p-1.5 text-[12px] text-fg shadow-lm-lg"
          >
            <div className="flex items-center justify-between gap-2 px-2.5 py-1 text-[11px] font-medium text-fg-faint select-none">
              <span className="flex min-w-0 items-center gap-1.5 truncate">
                <Link2 className="h-3 w-3 shrink-0 text-accent" />
                <span className="truncate">
                  {wireDropMenu.direction === 'downstream'
                    ? `由「${wireDropMenu.anchorTitle}」衍生并连接`
                    : `新建上游并连入「${wireDropMenu.anchorTitle}」`}
                </span>
              </span>
            </div>
            <div className="space-y-0.5">
              {wireDropMenu.candidates.map((cand, idx) => {
                const CandIcon =
                  cand.modality === 'text'
                    ? Type
                    : cand.modality === 'image'
                      ? ImageIcon
                      : cand.modality === 'video'
                        ? Video
                        : Music;
                return (
                  <button
                    key={`${cand.modality}_${cand.edgeSlot ?? idx}`}
                    type="button"
                    title={cand.desc}
                    onClick={() => {
                      const menu = wireDropMenu;
                      setWireDropMenu(null);
                      const spawnX =
                        menu.direction === 'downstream' ? menu.flowX : menu.flowX - 260;
                      const spawnY = menu.flowY - 90;
                      const newId = addNode(
                        cand.modality,
                        { x: Math.round(spawnX), y: Math.round(spawnY) },
                        cand.initialPatch,
                      );
                      if (newId) {
                        runWithoutTemporalHistory(() => {
                          onConnectEdge(
                            menu.direction === 'downstream'
                              ? {
                                  source: menu.anchorNodeId,
                                  target: newId,
                                  sourceHandle: null,
                                  targetHandle: null,
                                }
                              : {
                                  source: newId,
                                  target: menu.anchorNodeId,
                                  sourceHandle: null,
                                  targetHandle: null,
                                },
                            cand.edgeSlot ? { slot: cand.edgeSlot } : undefined,
                          );
                        });
                      }
                    }}
                    className="flex h-8 w-full items-center gap-2 rounded-[8px] px-2.5 text-left text-fg-muted transition-colors hover:bg-hover hover:text-fg cursor-pointer"
                  >
                    <CandIcon className="h-3.5 w-3.5 shrink-0" strokeWidth={1.75} />
                    <span className="min-w-0 flex-1 truncate text-[12px] font-medium text-fg">
                      {cand.label}
                    </span>
                  </button>
                );
              })}
            </div>
          </div>,
          document.body,
        )}

      {/* Blank-Canvas Right-Click Context Menu (portaled to document.body, clamped to stage bounds) */}
      {canEditActiveCanvas &&
        paneMenu &&
        typeof document !== 'undefined' &&
        createPortal(
          <div
            data-canvas-popover="true"
            style={{
              zIndex: LAYERS.CONTEXT_PORTAL,
              left: clampFixedLeftToStage(paneMenu.screenX, 224),
              top: clampFixedTopToStage(paneMenu.screenY, 296),
            }}
            className="lumen-anim-popover-tl fixed w-[224px] rounded-[12px] border border-line-strong bg-elevated p-1.5 text-[13px] text-fg shadow-lm-lg"
          >
            <div className="px-2.5 py-1 text-[11px] font-medium text-fg-faint select-none">
              在此位置新建
            </div>
            {(
              [
                { mod: 'text', label: t.canvas.nodeText, icon: Type, kbd: 'T' },
                { mod: 'image', label: t.canvas.nodeImage, icon: ImageIcon, kbd: 'I' },
                { mod: 'video', label: t.canvas.nodeVideo, icon: Video, kbd: 'V' },
                { mod: 'audio', label: t.canvas.nodeAudio, icon: Music, kbd: undefined },
              ] as const
            ).map((it) => {
              const Icon = it.icon;
              return (
                <button
                  key={it.mod}
                  type="button"
                  onClick={() => {
                    addNode(it.mod, { x: paneMenu.flowX, y: paneMenu.flowY });
                    setPaneMenu(null);
                  }}
                  className="flex h-8 w-full items-center justify-between gap-2 rounded-[8px] px-2.5 text-left text-fg-muted hover:bg-hover hover:text-fg cursor-pointer"
                >
                  <span className="flex items-center gap-2">
                    <Icon className="h-3.5 w-3.5 shrink-0" strokeWidth={1.75} />
                    <span>{it.label}</span>
                  </span>
                  {it.kbd && <Kbd>{it.kbd}</Kbd>}
                </button>
              );
            })}

            <div className="my-1 h-px bg-line" />

            <button
              type="button"
              onClick={() => {
                setPaneMenu(null);
                triggerCanvasUpload();
              }}
              className="flex h-8 w-full items-center justify-between gap-2 rounded-[8px] px-2.5 text-left text-fg-muted hover:bg-hover hover:text-fg cursor-pointer"
            >
              <span className="flex items-center gap-2">
                <Upload className="h-3.5 w-3.5 shrink-0" />
                <span>上传本地文件</span>
              </span>
              <Kbd>U</Kbd>
            </button>

            <div className="my-1 h-px bg-line" />

            <button
              type="button"
              disabled={clipboardCount === 0}
              onClick={() => {
                if (clipboardCount === 0) return;
                pasteClipboardNodes({ x: paneMenu.flowX, y: paneMenu.flowY });
                setPaneMenu(null);
              }}
              className={`flex h-8 w-full items-center justify-between gap-2 rounded-[8px] px-2.5 text-left ${
                clipboardCount > 0
                  ? 'text-fg-muted hover:bg-hover hover:text-fg cursor-pointer'
                  : 'text-fg-faint opacity-45 cursor-not-allowed'
              }`}
            >
              <span className="flex items-center gap-2">
                <ClipboardPaste className="h-3.5 w-3.5 shrink-0" />
                <span>{clipboardCount > 1 ? `粘贴 (${clipboardCount})` : '粘贴'}</span>
              </span>
              <Kbd>Ctrl+V</Kbd>
            </button>
          </div>,
          document.body,
        )}

      {/* Draft Comment Input Popover (portaled to document.body, clamped to stage bounds) */}
      {canEditActiveCanvas &&
        draftPin &&
        typeof document !== 'undefined' &&
        createPortal(
          <div
            data-canvas-popover="true"
            style={{
              zIndex: LAYERS.CONTEXT_PORTAL,
              left: clampFixedLeftToStage(draftPin.screenX, 272),
              top: clampFixedTopToStage(draftPin.screenY, 196),
            }}
            className="lumen-anim-popover-tl fixed w-[272px] rounded-[12px] border border-line-strong bg-elevated p-3 text-[12px] text-fg shadow-lm-lg"
          >
            <div className="mb-2 flex items-center justify-between gap-2 font-medium">
              <span className="truncate">
                {draftPin.nodeTitle ? `评论节点 · ${draftPin.nodeTitle}` : '添加画布评论'}
              </span>
              <span className="shrink-0 text-[11px] font-normal text-fg-faint tabular-nums">
                {draftPinText.length}/200
              </span>
            </div>
            <textarea
              rows={2}
              maxLength={200}
              autoFocus
              disabled={submittingPinMode !== null}
              value={draftPinText}
              onChange={(e) => setDraftPinText(e.target.value)}
              onKeyDown={(e) => {
                if (e.nativeEvent.isComposing || e.keyCode === 229) return;
                if (e.key === 'Enter' && !e.shiftKey) {
                  e.preventDefault();
                  if (submittingPinRef.current) return;
                  void handleSubmitPin(false);
                } else if (e.key === 'Tab') {
                  e.preventDefault();
                  if (submittingPinRef.current) return;
                  void handleSubmitPin(true);
                }
              }}
              placeholder="写下审片评论（Shift+Enter 换行，Enter 发布，Tab 交给 Agent）…"
              className="w-full resize-none rounded-[8px] border border-line bg-control p-2 text-[12px] text-fg placeholder:text-fg-faint outline-none focus:border-accent focus:bg-panel disabled:opacity-60"
            />
            <div className="mt-2.5 flex justify-end gap-1.5">
              <Button
                size="sm"
                variant="secondary"
                loading={submittingPinMode === 'comment'}
                disabled={submittingPinMode !== null}
                onClick={() => void handleSubmitPin(false)}
              >
                发布评论
              </Button>
              <Button
                size="sm"
                variant="primary"
                loading={submittingPinMode === 'agent'}
                disabled={submittingPinMode !== null}
                icon={<Send className="h-3 w-3" />}
                onClick={() => void handleSubmitPin(true)}
              >
                交给 Agent
              </Button>
            </div>
          </div>,
          document.body,
        )}

      {/* Non-intrusive Viewport Suggestion Bar (annotate-mode fallback; non-annotate renders inside BottomTaskComposer stack) */}
      {viewportSuggestion && !refPickSession && canvasToolMode === 'annotate' && (
        <div
          style={{ zIndex: LAYERS.DOCK_DRAWER }}
          className="pointer-events-none absolute inset-x-0 bottom-[124px] @max-[1240px]/stage:bottom-[160px] flex justify-center px-4 transition-[bottom] duration-180 ease-[var(--ease-out-smooth)]"
        >
          <div className="lumen-anim-pill-float pointer-events-auto flex items-center gap-2.5 rounded-[10px] border border-line-strong bg-elevated/95 py-1.5 pr-2 pl-3 text-[12px] text-fg shadow-lm-md backdrop-blur-md">
            <Compass className="h-3.5 w-3.5 shrink-0 text-accent" />
            <span className="max-w-[240px] truncate font-medium">
              {viewportSuggestion.label || `Agent 更新了 ${viewportSuggestion.nodeIds.length} 个对象`}
            </span>
            <Button
              size="sm"
              variant="primary"
              onClick={() => {
                const ids = viewportSuggestion.nodeIds;
                const doHighlight = viewportSuggestion.highlight !== false;
                setViewportSuggestion(null);
                if (doHighlight) pulseFlashingNodes(ids);
                const curNodes = useCanvasStore.getState().nodes;
                const existingIds = ids.filter((id) => curNodes.some((n) => n.id === id));
                if (existingIds.length > 0) {
                  void fitView({
                    nodes: existingIds.map((id) => ({ id })),
                    padding: 0.28,
                    maxZoom: DEFAULT_CANVAS_ZOOM,
                    duration: 420,
                  });
                }
              }}
              className="!h-6 !px-2.5 !text-[11px]"
            >
              跳转查看
            </Button>
            <IconButton
              size="xs"
              title="忽略"
              aria-label="忽略跳转提示"
              onClick={() => setViewportSuggestion(null)}
            >
              <X className="h-3.5 w-3.5" />
            </IconButton>
          </div>
        </div>
      )}

      {/* Interactive Reference-Picking Bar */}
      {refPickSession && (
        <div
          style={{ zIndex: LAYERS.INLINE_POPOVER }}
          className="pointer-events-none absolute inset-x-0 bottom-5 flex justify-center px-4"
        >
          <div className="lumen-anim-pill-float pointer-events-auto flex flex-wrap items-center gap-2.5 rounded-[12px] border border-accent/40 bg-elevated/95 px-3.5 py-2 text-[12px] text-fg shadow-lm-lg backdrop-blur-md">
            <span className="h-2 w-2 shrink-0 animate-pulse rounded-full bg-accent" />
            <div className="flex flex-wrap items-center gap-2">
              <span className="font-medium">
                {refPickSession.slotLabel
                  ? `点击画布图片节点为「${refPickSession.targetTitle}」选择${refPickSession.slotLabel}`
                  : `点击画布节点为「${refPickSession.targetTitle}」接入参考素材`}
              </span>
              {(Boolean(refPickSession.slotLabel) ||
                new Set(refPickSession.allowedModalities).size < 4) && (
                <Badge tone="neutral">
                  {refPickSession.slotLabel
                    ? '单选 · 仅可选有图节点'
                    : `可选：${refPickSession.allowedModalities
                        .map((m) =>
                          m === 'text'
                            ? '文本'
                            : m === 'image'
                              ? '图片'
                              : m === 'video'
                                ? '视频'
                                : '音频',
                        )
                        .join(' / ')}`}
                </Badge>
              )}
            </div>
            <span className="h-4 w-px bg-line" />
            <div className="flex items-center gap-1.5">
              <Button size="sm" variant="ghost" onClick={handleCancelRefPick}>
                取消
              </Button>
              <Button
                size="sm"
                variant="primary"
                icon={<Check className="h-3.5 w-3.5 stroke-[2.2]" />}
                onClick={handleConfirmRefPick}
              >
                完成 ({refPickSession.selectedSourceIds.length})
              </Button>
            </div>
          </div>
        </div>
      )}

      {/* Bottom Central Command Bar */}
      <div className={refPickSession ? 'hidden' : 'contents'}>
        <BottomTaskComposer
          onFocusNode={focusNodeSmooth}
          getViewportCenter={getViewportCenter}
        />
      </div>

      {/* Bottom-Right View Status Bar + On-Demand Deferred Modals & Studios */}
      <CanvasBottomRightControls onAutoLayout={onAutoLayout} />
      <ErrorBoundary
        variant="modal"
        resetKeys={[activeCanvasId]}
        onReset={closeAllCanvasModals}
      >
        <DeferredCanvasModals
          getViewportCenter={getViewportCenter}
          onFocusNode={focusNodeSmooth}
        />
      </ErrorBoundary>
    </main>
  );
}

export function InfiniteCanvas() {
  return (
    <ReactFlowProvider>
      <CanvasInner />
    </ReactFlowProvider>
  );
}
