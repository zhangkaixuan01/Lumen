import { useCopy } from '@/lib/localeText';
import { useSharedAccess } from './useSharedAccess';
import { motionDuration } from '@/lib/motion';
import { labelFor } from '@/lib/collaborationLabels';
import { flowNodes, VIRTUALIZE_ABOVE } from '@/lib/flowGeometry';
import {
  type CSSProperties,
  lazy,
  memo,
  Suspense,
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from 'react';
import {
  Background,
  BackgroundVariant,
  PanOnScrollMode,
  ReactFlow,
  ReactFlowProvider,
  useReactFlow,
  useStore,
  useStoreApi,
} from '@xyflow/react';
import {
  Clapperboard,
  Copy,
  Eye,
  Loader2,
  Maximize2,
  Minus,
  Plus,
  Sparkles,
} from 'lucide-react';
import '@/styles/canvas-flow.css';
import { fetchProviderSettingsApi, mapProviderSettingsToRuntimeStatus } from '@/api';
import { ScissorEdge } from '@/components/canvas/edges/ScissorEdge';
import { GroupNode } from '@/components/canvas/nodes/GroupNode';
import { MediaNode } from '@/components/canvas/nodes/MediaNode';
import { LumenLogo } from '@/components/common/LumenLogo';
import { Badge, Button, IconButton, Tooltip } from '@/components/ui';
import { isAgentProviderConfigured } from '@/config/agentPreferences';
import { cloneCanvasApi, triggerReceptionRun } from '@/lib/api';
import { LAYERS } from '@/lib/layers';
import { isPlayableCanvasVideoNode } from '@/lib/mediaTools';
import { normalizeCanvasShiftWheel } from '@/lib/viewportGeometry';
import { useAudioPlaybackStore } from '@/store/useAudioPlaybackStore';
import { getNavigationSeq, getSessionGeneration } from '@/store/useNavigationStore';
import { useAuthStore } from '@/store/useAuthStore';
import {
  mapApiEdges,
  mapApiNodes,
  runWithoutTemporalHistory,
  useCanvasStore,
} from '@/store/useCanvasStore';
import { usePreferencesStore } from '@/store/usePreferencesStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import type { AccessRole, CanvasSettingsData, CanvasSummary } from '@/types/canvas';

const FullscreenMediaModal = lazy(() =>
  import('@/components/canvas/studios/FullscreenMediaModal').then((m) => ({
    default: m.FullscreenMediaModal,
  })),
);
const StoryboardPlayerModal = lazy(() =>
  import('@/components/canvas/studios/StoryboardPlayerModal').then((m) => ({
    default: m.StoryboardPlayerModal,
  })),
);

const NODE_TYPES = {
  mediaNode: MediaNode,
  groupNode: GroupNode,
};

const EDGE_TYPES = {
  scissorEdge: ScissorEdge,
};

const DEFAULT_SHARED_ZOOM = 0.82;
const SHARED_FIT_VIEW_OPTIONS = {
  padding: 0.28,
  maxZoom: DEFAULT_SHARED_ZOOM,
};

const SharedViewportSync = memo(function SharedViewportSync() {
  const rfStore = useStoreApi();
  const width = useStore(s => s.width);
  const height = useStore(s => s.height);
  const { getViewport, setViewport } = useReactFlow();
  const previousSize = useRef<{ width: number; height: number } | null>(null);
  useLayoutEffect(() => {
    if (!width || !height) return;
    const prev = previousSize.current;
    previousSize.current = { width, height };
    // Leave initial fitView alone. Keep the current world point centered on resize.
    if (!prev || (prev.width === width && prev.height === height)) return;
    const { x, y, zoom } = getViewport();
    void setViewport({ x: x + (width - prev.width) / 2, y: y + (height - prev.height) / 2, zoom });
  }, [width, height, getViewport, setViewport]);

  useEffect(() => {
    let nodesEl: HTMLElement | null = null;
    let lastZoom = -1;
    const applyZoom = (zoom: number) => {
      if (!(zoom > 0) || Math.abs(zoom - lastZoom) < 0.001) return;
      if (!nodesEl || !nodesEl.isConnected) {
        const root = rfStore.getState().domNode;
        nodesEl =
          (root?.querySelector('.react-flow__nodes') as HTMLElement | null) ??
          (document.querySelector('.react-flow__nodes') as HTMLElement | null);
      }
      if (!nodesEl) return;
      lastZoom = zoom;
      nodesEl.style.setProperty('--lumen-inv-zoom', String(1 / Math.max(0.15, zoom)));
    };
    applyZoom(rfStore.getState().transform[2] || DEFAULT_SHARED_ZOOM);
    return rfStore.subscribe((state) => {
      applyZoom(state.transform[2]);
    });
  }, [rfStore]);
  return null;
});

const SharedZoomBar = memo(function SharedZoomBar() {
  const pct = useStore((s) => Math.round((s.transform[2] || DEFAULT_SHARED_ZOOM) * 100));
  const { zoomIn, zoomOut, zoomTo, fitView } = useReactFlow();

  return (
    <div
      style={{ zIndex: LAYERS.CANVAS_CHROME }}
      className="pointer-events-auto absolute right-4 bottom-4 flex h-9 items-center gap-0.5 rounded-[10px] border border-line bg-elevated/92 p-1 text-fg shadow-lm-md backdrop-blur-md select-none"
    >
      <Tooltip label={labelFor("缩小视口")} side="top">
        <IconButton
          size="sm"
          aria-label={labelFor("缩小视口")}
          disabled={pct <= 16}
          onClick={() => void zoomOut({ duration: motionDuration(160) })}
        >
          <Minus className="h-3.5 w-3.5" />
        </IconButton>
      </Tooltip>

      <Tooltip label={labelFor("重置为 100%")} side="top">
        <button
          type="button"
          onClick={() => void zoomTo(1, { duration: motionDuration(160) })}
          className="h-7 min-w-[46px] rounded-[6px] px-1.5 text-center text-[12px] font-medium text-fg-muted tabular-nums transition-colors hover:bg-hover hover:text-fg cursor-pointer"
        >
          {pct}%
        </button>
      </Tooltip>

      <Tooltip label={labelFor("放大视口")} side="top">
        <IconButton
          size="sm"
          aria-label={labelFor("放大视口")}
          disabled={pct >= 219}
          onClick={() => void zoomIn({ duration: motionDuration(160) })}
        >
          <Plus className="h-3.5 w-3.5" />
        </IconButton>
      </Tooltip>

      <div className="mx-0.5 h-4 w-px bg-line" />

      <Tooltip label={labelFor("适应全部节点")} side="top">
        <button
          type="button"
          onClick={() => void fitView({ ...SHARED_FIT_VIEW_OPTIONS, duration: motionDuration(220) })}
          className="inline-flex h-7 items-center gap-1.5 rounded-[6px] px-2 text-[12px] font-medium text-fg-muted transition-colors hover:bg-hover hover:text-fg cursor-pointer"
        >
          <Maximize2 className="h-3.5 w-3.5" />
          <span>{labelFor("适应画布")}</span>
        </button>
      </Tooltip>
    </div>
  );
});

export function SharedCanvasView() {
  const sharedCanvasId = useCanvasStore((s) => s.sharedCanvasId);
  return <SharedCanvasPage key={sharedCanvasId} sharedCanvasId={sharedCanvasId} />;
}

function SharedCanvasPage({ sharedCanvasId }: { sharedCanvasId: string | null }) {
  const copy = useCopy();
  const storeNodes = useCanvasStore((s) => s.nodes);
  const storeEdges = useCanvasStore((s) => s.edges);
  const onNodesChange = useCanvasStore((s) => s.onNodesChange);
  const goHome = useCanvasStore((s) => s.goHome);
  const enterAuth = useCanvasStore((s) => s.enterAuth);
  const openCanvasInWorkspace = useCanvasStore((s) => s.openCanvasInWorkspace);
  const setReceptionOpen = useCanvasStore((s) => s.setReceptionOpen);

  const token = useAuthStore((s) => s.token);
  const user = useAuthStore((s) => s.user);
  const setAuthMode = useAuthStore((s) => s.setAuthMode);
  const setPendingIntent = useAuthStore((s) => s.setPendingIntent);
  const resolvedTheme = usePreferencesStore((s) => s.resolvedTheme);
  const setComposerBanner = useRuntimeStore((s) => s.setComposerBanner);
  const setActiveRun = useRuntimeStore((s) => s.setActiveRun);
  const openStoryboardPlayer = useRuntimeStore((s) => s.openStoryboardPlayer);
  const openFullscreenNode = useRuntimeStore((s) => s.openFullscreenNode);

  const isDark = resolvedTheme === 'dark';
  const isAuthenticated = Boolean(token && user);

  const [cloning, setCloning] = useState(false);

  const stageWrapRef = useRef<HTMLDivElement | null>(null);
  const prevStoreSnapRef = useRef<{
    generation: number;
    activeCanvasId: string;
    canvases: CanvasSummary[];
    canEdit: boolean;
    accessRole: AccessRole;
    canvasSettings: CanvasSettingsData;
  } | null>(null);
  const hydratedSharedIdRef = useRef<string | null>(null);

  useEffect(() => {
    if (!sharedCanvasId) return;
    useRuntimeStore.getState().openFullscreenNode(null);
    useRuntimeStore.getState().closeStoryboardPlayer();
    const snap = useCanvasStore.getState();
    if (!prevStoreSnapRef.current) {
      prevStoreSnapRef.current = {
        generation: getSessionGeneration(),
        activeCanvasId: snap.activeCanvasId,
        canvases: snap.canvases,
        canEdit: snap.canEditActiveCanvas,
        accessRole: snap.activeCanvasAccessRole,
        canvasSettings: snap.canvasSettings,
      };
    }
    runWithoutTemporalHistory(() => {
      useCanvasStore.setState({ nodes: [], edges: [] });
    });
  }, [sharedCanvasId]);

  const clearPreview = useCallback(() => {
    const prev = prevStoreSnapRef.current;
    if (!prev || prev.generation !== getSessionGeneration()) return;
    useAudioPlaybackStore.getState().stop();
    useRuntimeStore.getState().openFullscreenNode(null);
    useRuntimeStore.getState().closeStoryboardPlayer();
    hydratedSharedIdRef.current = null;
    runWithoutTemporalHistory(() => {
      useCanvasStore.setState({
        activeCanvasId: '', nodes: [], edges: [], canvases: prev.canvases,
        canvasSettings: { memories: [], comments: [] },
        canEditActiveCanvas: false, activeCanvasAccessRole: 'viewer',
      });
    });
    useCanvasStore.getState().syncUnresolvedCommentCounts();
  }, []);
  const { detail, failure, checking, verify, handleCloneError } = useSharedAccess(sharedCanvasId, clearPreview);

  const roNodes = useMemo(
    () => (detail ? mapApiNodes(detail.nodes).map((n) => ({ ...n, draggable: false })) : []),
    [detail],
  );
  const roEdges = useMemo(() => (detail ? mapApiEdges(detail.edges) : []), [detail]);

  const playableVideoCount = useMemo(
    () => roNodes.filter(isPlayableCanvasVideoNode).length,
    [roNodes],
  );

  // Sync read-only nodes/edges, activeCanvasId & summary entry into useCanvasStore so FullscreenMediaModal & StoryboardPlayerModal display detail.title and never target a stale canvas
  useEffect(() => {
    if (!detail) return;
    const prev = prevStoreSnapRef.current;
    if (!prev || prev.generation !== getSessionGeneration()) return;
    hydratedSharedIdRef.current = detail.id;

    const sharedSummary: CanvasSummary = {
      ...detail,
      id: detail.id,
      title: detail.title,
      space_type: detail.space_type ?? 'personal',
      folder_id: detail.folder_id ?? null,
      threads: detail.threads ?? [],
    };
    const baseCanvases = prev.canvases;
    const nextCanvases = baseCanvases.some((c) => c.id === detail.id)
      ? baseCanvases.map((c) => (c.id === detail.id ? { ...c, title: detail.title } : c))
      : [sharedSummary, ...baseCanvases];

    runWithoutTemporalHistory(() => {
      useCanvasStore.setState({
        activeCanvasId: detail.id,
        canvases: nextCanvases,
        nodes: roNodes,
        edges: roEdges,
        canEditActiveCanvas: false,
        activeCanvasAccessRole: 'viewer',
        canvasSettings: {
          ...(detail.settings ?? {}),
          memories: Array.isArray(detail.settings?.memories) ? detail.settings.memories : [],
          comments: Array.isArray(detail.settings?.comments) ? detail.settings.comments : [],
        },
      });
    });
    useCanvasStore.getState().syncUnresolvedCommentCounts();
  }, [detail, roNodes, roEdges]);

  // Clean up modals and restore store state on unmount (unless already navigated into a workspace canvas via Clone)
  useEffect(() => {
    return () => {
      useAudioPlaybackStore.getState().stop();
      const rt = useRuntimeStore.getState();
      rt.openFullscreenNode(null);
      rt.closeStoryboardPlayer();

      const cs = useCanvasStore.getState();
      const sharedId = hydratedSharedIdRef.current;
      const prev = prevStoreSnapRef.current;
      if (cs.currentView !== 'canvas' && prev?.generation === getSessionGeneration()) {
        const restoredActiveId =
          cs.currentView === 'home' || cs.currentView === 'auth'
            ? ''
            : prev?.activeCanvasId && prev.activeCanvasId !== sharedId
              ? prev.activeCanvasId
              : '';
        const restoredCanvases = prev
          ? prev.canvases
          : sharedId
            ? cs.canvases.filter((c) => c.id !== sharedId)
            : cs.canvases;
        runWithoutTemporalHistory(() => {
          useCanvasStore.setState({
            activeCanvasId: restoredActiveId,
            canvases: restoredCanvases,
            nodes: [],
            edges: [],
            canEditActiveCanvas: prev?.canEdit ?? true,
            activeCanvasAccessRole: prev?.accessRole ?? 'owner',
            canvasSettings: prev?.canvasSettings ?? { memories: [], comments: [] },
          });
        });
        useCanvasStore.getState().syncUnresolvedCommentCounts();
      }
    };
  }, []);

  const handleClone = async (explainWorkflow: boolean) => {
    if (!sharedCanvasId || checking || cloning || !detail) return;
    if (!isAuthenticated) {
      setPendingIntent({ type: 'open_share', canvasId: sharedCanvasId });
      setAuthMode('login');
      enterAuth('login');
      return;
    }
    const generation = getSessionGeneration();
    const sourceNav = getNavigationSeq();
    const sameSession = () => getSessionGeneration() === generation && useAuthStore.getState().user?.id === user?.id;
    const atSource = () => {
      const current = useCanvasStore.getState();
      return sameSession() && getNavigationSeq() === sourceNav &&
        current.currentView === 'shared' && current.sharedCanvasId === sharedCanvasId;
    };
    setCloning(true);
    const permitted = await verify();
    try {
      if (!permitted?.() || !atSource()) return;
      const cloned = await cloneCanvasApi(sharedCanvasId, true);
      if (!permitted() || !atSource()) return;
      await openCanvasInWorkspace(cloned.id);
      const destNav = getNavigationSeq();
      const atCopy = () => {
        const current = useCanvasStore.getState();
        return sameSession() && getNavigationSeq() === destNav &&
          current.currentView === 'canvas' && current.activeCanvasId === cloned.id;
      };
      if (!atCopy()) return;
      if (explainWorkflow) {
        let pStatus = useRuntimeStore.getState().providerStatus;
        if (!pStatus.loaded) {
          const fetched = await fetchProviderSettingsApi().catch(() => null);
          if (!atCopy()) return;
          if (fetched) {
            pStatus = mapProviderSettingsToRuntimeStatus(fetched);
            useRuntimeStore.getState().setProviderStatus(pStatus);
            usePreferencesStore.getState().syncAgentModelForProviderStatus(pStatus);
          }
        }
        const prefAgentModel = usePreferencesStore.getState().agentModel;
        if (!pStatus.loaded || (!pStatus.deepseekEnabled && !pStatus.arkEnabled)) {
          setComposerBanner({
            kind: 'delivered',
            agentText: labelFor("已克隆到个人空间"),
          });
        } else {
          let resolvedBrain: string = prefAgentModel;
          if (pStatus.loaded && !isAgentProviderConfigured(prefAgentModel, pStatus)) {
            if (pStatus.arkEnabled && !pStatus.deepseekEnabled) {
              resolvedBrain = 'volcengine:doubao-seed-evolving';
            } else if (pStatus.deepseekEnabled) {
              resolvedBrain = 'deepseek:deepseek-flash';
            }
          }
          const res = await triggerReceptionRun(
            cloned.id,
            '请帮我解读这张共享画布的创作思路、节点分工与上下游连线逻辑，并告诉我接下来可以怎样继续拓展修改。',
            { model: resolvedBrain },
          ).catch(() => null);
          if (!atCopy()) return;
          if (res) {
            setReceptionOpen(true, { persist: false });
            if (res.status !== 'queued') {
              setActiveRun(res.run_id, res.status, res.thread_id);
            }
            setComposerBanner({
              kind: 'delivered',
              agentText: '已克隆到个人空间，Agent 正在解读画布…',
            });
          } else {
            setComposerBanner({
              kind: 'delivered',
              agentText: labelFor("已克隆到个人空间"),
            });
          }
        }
      } else {
        setComposerBanner({
          kind: 'delivered',
          agentText: labelFor("已克隆到个人空间"),
        });
      }
    } catch (err) {
      if (!atSource() || !permitted?.() || handleCloneError(err)) return;
      useRuntimeStore.getState().showToast(err instanceof Error ? err.message : labelFor("克隆画布失败"), 'warning');
    } finally {
      setCloning(false);
    }
  };

  const hydrated = detail && hydratedSharedIdRef.current === detail.id;
  const effectiveNodes = hydrated && storeNodes.length > 0 ? storeNodes : roNodes;
  const displayNodes = useMemo(() => flowNodes(effectiveNodes), [effectiveNodes]);
  const effectiveEdges = hydrated && storeEdges.length > 0 ? storeEdges : roEdges;

  if (failure) {
    return (
      <div className="flex h-screen w-screen flex-col items-center justify-center gap-4 bg-canvas px-4 text-fg">
        <div role="status" className="text-sm font-semibold">
          {failure === 'denied'
            ? copy('公开分享不可用', '公開分享無法使用', 'Public sharing unavailable')
            : copy('无法确认访问权限', '無法確認存取權限', 'Unable to verify access')}
        </div>
        <Button loading={checking} onClick={() => void verify()}>{labelFor("重新加载")}</Button>
        <Button variant="secondary" onClick={goHome}>
          {labelFor("返回首页")}
        </Button>
      </div>
    );
  }

  if (!detail) {
    return (
      <div className="flex h-screen w-screen items-center justify-center gap-2 bg-canvas text-[13px] text-fg-muted">
        <Loader2 className="h-4 w-4 animate-spin text-accent" />
        <span>{labelFor("正在加载只读分享画布...")}</span>
      </div>
    );
  }


  return (
    <div className="relative flex h-screen w-screen flex-col overflow-hidden bg-canvas text-fg">
      <header
        style={{ zIndex: LAYERS.CANVAS_CHROME }}
        className="flex min-h-13 shrink-0 flex-wrap items-center justify-between gap-2 border-b border-line bg-shell/90 px-3 py-2 backdrop-blur-md sm:px-5"
      >
        <div className="flex min-w-0 items-center gap-2.5">
          <button
            type="button"
            onClick={goHome}
            title={labelFor("返回首页")}
            className="inline-flex shrink-0 items-center rounded-[8px] px-1.5 py-1 transition-colors hover:bg-hover cursor-pointer"
          >
            <LumenLogo size={19} tone={isDark ? 'light' : 'dark'} showWordmark animateOnBoot />
          </button>

          <span className="text-[14px] text-fg-faint select-none">/</span>

          <span className="max-w-[260px] truncate text-[14px] font-semibold text-fg">
            {detail.title}
          </span>

          <Badge tone="neutral">
            <Eye className="h-3 w-3" />
            <span>{labelFor("只读浏览")}</span>
          </Badge>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          {playableVideoCount >= 2 && (
            <Button
              variant="secondary"
              size="md"
              icon={<Clapperboard className="h-3.5 w-3.5" />}
              onClick={() => openStoryboardPlayer()}
            >
              {labelFor("分镜连播预览 (")}{playableVideoCount} {labelFor("镜)")}
            </Button>
          )}

          <Button
            variant="secondary"
            size="md"
            disabled={cloning || checking}
            icon={<Sparkles className="h-3.5 w-3.5 text-accent" />}
            onClick={() => void handleClone(true)}
          >
            {labelFor("解读创作思路")}
          </Button>

          <Button
            variant="primary"
            size="md"
            loading={cloning}
            disabled={cloning || checking}
            icon={<Copy className="h-3.5 w-3.5" />}
            onClick={() => void handleClone(false)}
          >
            {isAuthenticated ? labelFor("克隆到我的空间") : labelFor("登录并克隆到我的空间")}
          </Button>
        </div>
      </header>

      <div
        ref={stageWrapRef}
        onWheelCapture={normalizeCanvasShiftWheel}
        style={{ '--lumen-inv-zoom': String(1 / DEFAULT_SHARED_ZOOM) } as CSSProperties}
        className="relative min-h-0 flex-1 bg-canvas"
      >
        <ReactFlowProvider>
          <ReactFlow
            nodes={displayNodes}
            edges={effectiveEdges}
            onNodesChange={onNodesChange}
            onNodeDoubleClick={(_e, nd) => {
              if (nd.type === 'mediaNode') {
                openFullscreenNode(nd.id, false);
              }
            }}
            nodeTypes={NODE_TYPES}
            edgeTypes={EDGE_TYPES}
            nodesDraggable={false}
            nodesConnectable={false}
            elementsSelectable
            panOnScroll
            panOnScrollMode={PanOnScrollMode.Free}
            panOnScrollSpeed={0.8}
            zoomOnScroll={false}
            zoomOnPinch
            zoomActivationKeyCode={['Control', 'Meta']}
            zoomOnDoubleClick={false}
            colorMode={resolvedTheme}
            onlyRenderVisibleElements={effectiveNodes.length > VIRTUALIZE_ABOVE}
            defaultViewport={{ x: 0, y: 0, zoom: DEFAULT_SHARED_ZOOM }}
            fitView
            fitViewOptions={SHARED_FIT_VIEW_OPTIONS}
            minZoom={0.15}
            maxZoom={2.2}
            proOptions={{ hideAttribution: true }}
          >
            <SharedViewportSync />
            <Background
              variant={BackgroundVariant.Dots}
              gap={20}
              size={1}
              color="var(--lm-canvas-dot)"
            />
          </ReactFlow>
          <SharedZoomBar />
        </ReactFlowProvider>
      </div>

      <Suspense fallback={null}>
        <FullscreenMediaModal />
        <StoryboardPlayerModal />
      </Suspense>
    </div>
  );
}
