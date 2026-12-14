import { create } from 'zustand';
import {
  awaitPendingMcpToggles,
  clearPendingMcpToggles,
  createMcpConnectorApi,
  deleteMcpConnectorApi,
  fetchMcpConnectorsApi,
  type McpConnectorCreatePayload,
  type McpConnectorItem,
  type McpConnectorPreset,
  type McpConnectorUpdatePayload,
  syncMcpConnectorToolsApi,
  trackPendingMcpToggle,
  updateMcpConnectorApi,
} from '@/api/mcpConnectors';
import { useAuthStore } from '@/store/useAuthStore';

interface McpConnectorsState {
  connectors: McpConnectorItem[];
  presets: McpConnectorPreset[];
  limits: { max_connectors: number; max_enabled: number };
  loading: boolean;
  loadedForUserId: string | null;
  togglingIds: Record<string, boolean>;
  error: string | null;

  ensureLoaded: (force?: boolean) => Promise<void>;
  toggleEnabled: (connectorId: string, nextEnabled: boolean) => Promise<McpConnectorItem>;
  awaitPendingToggles: () => Promise<void>;
  createConnector: (payload: McpConnectorCreatePayload) => Promise<McpConnectorItem>;
  updateConnector: (
    connectorId: string,
    payload: McpConnectorUpdatePayload,
  ) => Promise<McpConnectorItem>;
  syncConnectorTools: (connectorId: string) => Promise<McpConnectorItem>;
  deleteConnector: (connectorId: string) => Promise<void>;
  reset: () => void;
}

let inFlightLoadPromise: Promise<void> | null = null;
let inFlightUserId: string | null = null;
let inFlightLoadSeq = 0;

export const useMcpConnectorsStore = create<McpConnectorsState>((set, get) => ({
  connectors: [],
  presets: [],
  limits: { max_connectors: 10, max_enabled: 5 },
  loading: false,
  loadedForUserId: null,
  togglingIds: {},
  error: null,

  ensureLoaded: async (force = false) => {
    const uid = useAuthStore.getState().user?.id ?? null;
    if (!uid) {
      if (
        get().loadedForUserId !== null ||
        get().connectors.length > 0 ||
        get().error !== null
      ) {
        set({
          connectors: [],
          loadedForUserId: null,
          togglingIds: {},
          loading: false,
          error: null,
        });
      }
      return;
    }

    const canReuseInFlight = !force && inFlightLoadPromise !== null && inFlightUserId === uid;
    if (get().loadedForUserId !== uid) {
      if (!canReuseInFlight) {
        set({
          connectors: [],
          loadedForUserId: null,
          togglingIds: {},
          loading: true,
          error: null,
        });
      }
    } else if (!force) {
      return;
    }

    if (canReuseInFlight && inFlightLoadPromise) {
      return inFlightLoadPromise;
    }

    set({ loading: true, error: null });
    const loadSeq = ++inFlightLoadSeq;
    inFlightUserId = uid;
    const runPromise = (async () => {
      try {
        const res = await fetchMcpConnectorsApi();
        if (useAuthStore.getState().user?.id !== uid) return;
        set({
          connectors: res.connectors,
          presets: res.presets,
          limits: res.limits,
          loadedForUserId: uid,
          loading: false,
          error: null,
        });
      } catch (err) {
        if (useAuthStore.getState().user?.id !== uid) return;
        set({
          loading: false,
          error: err instanceof Error ? err.message : '加载连接器失败',
        });
      } finally {
        if (inFlightLoadSeq === loadSeq) {
          inFlightLoadPromise = null;
          inFlightUserId = null;
        }
      }
    })();
    inFlightLoadPromise = runPromise;

    return runPromise;
  },

  toggleEnabled: async (connectorId, nextEnabled) => {
    const uid = useAuthStore.getState().user?.id ?? null;
    const prevEnabled = get().connectors.find((c) => c.id === connectorId)?.is_enabled;
    set((s) => ({
      togglingIds: { ...s.togglingIds, [connectorId]: true },
      connectors: s.connectors.map((c) =>
        c.id === connectorId ? { ...c, is_enabled: nextEnabled } : c,
      ),
    }));
    const task = (async () => {
      try {
        const updated = await updateMcpConnectorApi(connectorId, { is_enabled: nextEnabled });
        if ((useAuthStore.getState().user?.id ?? null) !== uid) {
          return updated;
        }
        set((s) => {
          const nextToggling = { ...s.togglingIds };
          delete nextToggling[connectorId];
          return {
            togglingIds: nextToggling,
            connectors: s.connectors.map((c) => (c.id === connectorId ? updated : c)),
          };
        });
        return updated;
      } catch (err) {
        if ((useAuthStore.getState().user?.id ?? null) === uid) {
          set((s) => {
            const nextToggling = { ...s.togglingIds };
            delete nextToggling[connectorId];
            return {
              togglingIds: nextToggling,
              connectors:
                prevEnabled === undefined
                  ? s.connectors
                  : s.connectors.map((c) =>
                      c.id === connectorId ? { ...c, is_enabled: prevEnabled } : c,
                    ),
            };
          });
        }
        throw err;
      }
    })();
    return trackPendingMcpToggle(task);
  },

  awaitPendingToggles: async () => {
    await awaitPendingMcpToggles();
  },

  createConnector: async (payload) => {
    const uid = useAuthStore.getState().user?.id ?? null;
    const created = await createMcpConnectorApi(payload);
    if ((useAuthStore.getState().user?.id ?? null) !== uid) return created;
    set((s) => ({
      connectors: [...s.connectors, created],
    }));
    return created;
  },

  updateConnector: async (connectorId, payload) => {
    const uid = useAuthStore.getState().user?.id ?? null;
    const updated = await updateMcpConnectorApi(connectorId, payload);
    if ((useAuthStore.getState().user?.id ?? null) !== uid) return updated;
    set((s) => ({
      connectors: s.connectors.map((c) => (c.id === connectorId ? updated : c)),
    }));
    return updated;
  },

  syncConnectorTools: async (connectorId) => {
    const uid = useAuthStore.getState().user?.id ?? null;
    const updated = await syncMcpConnectorToolsApi(connectorId);
    if ((useAuthStore.getState().user?.id ?? null) !== uid) return updated;
    set((s) => ({
      connectors: s.connectors.map((c) => (c.id === connectorId ? updated : c)),
    }));
    return updated;
  },

  deleteConnector: async (connectorId) => {
    const uid = useAuthStore.getState().user?.id ?? null;
    await deleteMcpConnectorApi(connectorId);
    if ((useAuthStore.getState().user?.id ?? null) !== uid) return;
    set((s) => ({
      connectors: s.connectors.filter((c) => c.id !== connectorId),
    }));
  },

  reset: () => {
    inFlightLoadSeq += 1;
    inFlightLoadPromise = null;
    inFlightUserId = null;
    clearPendingMcpToggles();
    set({
      connectors: [],
      loadedForUserId: null,
      loading: false,
      togglingIds: {},
      error: null,
    });
  },
}));
