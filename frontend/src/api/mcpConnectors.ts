import { API_BASE, authHeaders, parseErrorMessage } from './client';

const pendingMcpTogglePromises = new Set<Promise<unknown>>();

export function trackPendingMcpToggle<T>(promise: Promise<T>): Promise<T> {
  const tracked: Promise<void> = promise
    .then(
      () => undefined,
      () => undefined,
    )
    .finally(() => {
      pendingMcpTogglePromises.delete(tracked);
    });
  pendingMcpTogglePromises.add(tracked);
  return promise;
}

export function clearPendingMcpToggles(): void {
  pendingMcpTogglePromises.clear();
}

export async function awaitPendingMcpToggles(timeoutMs = 3000): Promise<void> {
  if (pendingMcpTogglePromises.size === 0) return;
  const safeTimeoutMs = Number.isFinite(timeoutMs) && timeoutMs > 0 ? timeoutMs : 3000;
  const deadline = Date.now() + safeTimeoutMs;
  for (let attempt = 0; attempt < 2 && pendingMcpTogglePromises.size > 0; attempt += 1) {
    const remainingMs = deadline - Date.now();
    if (remainingMs <= 0) return;
    const batch = Array.from(pendingMcpTogglePromises);
    if (batch.length === 0) return;
    let timer: ReturnType<typeof setTimeout> | null = null;
    let timedOut = false;
    try {
      await Promise.race([
        Promise.allSettled(batch),
        new Promise<void>((resolve) => {
          timer = setTimeout(() => {
            timedOut = true;
            resolve();
          }, remainingMs);
        }),
      ]);
    } catch {
      return;
    } finally {
      if (timer !== null) {
        clearTimeout(timer);
      }
    }
    if (timedOut) return;
  }
}

export type McpTransportKind = 'streamable_http' | 'sse';
export type McpTransportProbeKind = 'auto' | McpTransportKind;
export type McpAuthType = 'none' | 'bearer' | 'api_key_header';
export type McpPermissionMode = 'read_only' | 'confirm_writes' | 'auto';
export type McpToolAccessKind = 'read' | 'write';

export interface McpToolSnapshotItem {
  name: string;
  description: string;
  input_schema: Record<string, unknown>;
  access_kind: McpToolAccessKind;
  user_overridden?: boolean;
  schema_sha256?: string;
}

export interface McpConnectorItem {
  id: string;
  slug: string;
  name: string;
  preset_key: string | null;
  transport: McpTransportKind;
  endpoint_url: string;
  auth_type: McpAuthType;
  auth_header_name: string | null;
  has_auth_token: boolean;
  auth_token_masked: string;
  custom_headers_masked: Record<string, string>;
  credential_corrupted: boolean;
  permission_mode: McpPermissionMode;
  is_enabled: boolean;
  tools: McpToolSnapshotItem[];
  enabled_tool_names: string[];
  tool_count: number;
  enabled_tool_count: number;
  last_tested_at: string | null;
  last_error: string | null;
  created_at: string | null;
  updated_at: string | null;
}

export interface McpConnectorPreset {
  key: string;
  name: string;
  slug: string;
  transport: McpTransportKind;
  auth_type: McpAuthType;
  permission_mode: McpPermissionMode;
  endpoint_placeholder: string;
}

export interface McpConnectorsListResponse {
  connectors: McpConnectorItem[];
  presets: McpConnectorPreset[];
  limits: {
    max_connectors: number;
    max_enabled: number;
  };
}

export interface McpConnectorProbePayload {
  endpoint_url: string;
  transport?: McpTransportProbeKind;
  auth_type?: McpAuthType;
  auth_header_name?: string | null;
  auth_token?: string | null;
  custom_headers?: Record<string, string> | null;
  connector_id?: string | null;
}

export interface McpConnectorProbeResponse {
  ok: boolean;
  detected_transport: McpTransportKind;
  normalized_url: string;
  server_name: string;
  server_version: string;
  latency_ms: number;
  tools: McpToolSnapshotItem[];
  dropped_tool_count: number;
}

export interface McpConnectorCreatePayload {
  name: string;
  slug: string;
  preset_key?: string | null;
  transport: McpTransportKind;
  endpoint_url: string;
  auth_type: McpAuthType;
  auth_header_name?: string | null;
  auth_token?: string | null;
  custom_headers?: Record<string, string> | null;
  permission_mode: McpPermissionMode;
  is_enabled: boolean;
  tools_snapshot?: McpToolSnapshotItem[] | null;
  enabled_tool_names?: string[] | null;
  tool_access_overrides?: Record<string, McpToolAccessKind> | null;
}

export interface McpConnectorUpdatePayload {
  name?: string;
  slug?: string;
  preset_key?: string | null;
  transport?: McpTransportKind;
  endpoint_url?: string;
  auth_type?: McpAuthType;
  auth_header_name?: string | null;
  auth_token?: string | null;
  custom_headers?: Record<string, string> | null;
  permission_mode?: McpPermissionMode;
  is_enabled?: boolean;
  tools_snapshot?: McpToolSnapshotItem[] | null;
  enabled_tool_names?: string[] | null;
  tool_access_overrides?: Record<string, McpToolAccessKind> | null;
}

export async function fetchMcpConnectorsApi(): Promise<McpConnectorsListResponse> {
  const res = await fetch(`${API_BASE}/mcp-connectors`, {
    headers: authHeaders(),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '加载 MCP 连接器失败'));
  return res.json();
}

export async function probeMcpConnectorApi(
  payload: McpConnectorProbePayload,
): Promise<McpConnectorProbeResponse> {
  const res = await fetch(`${API_BASE}/mcp-connectors/probe`, {
    method: 'POST',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify(payload),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '连接测试失败'));
  return res.json();
}

export async function createMcpConnectorApi(
  payload: McpConnectorCreatePayload,
): Promise<McpConnectorItem> {
  const res = await fetch(`${API_BASE}/mcp-connectors`, {
    method: 'POST',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify(payload),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '添加连接器失败'));
  return res.json();
}

export async function updateMcpConnectorApi(
  connectorId: string,
  payload: McpConnectorUpdatePayload,
): Promise<McpConnectorItem> {
  const res = await fetch(`${API_BASE}/mcp-connectors/${encodeURIComponent(connectorId)}`, {
    method: 'PATCH',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify(payload),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '更新连接器失败'));
  return res.json();
}

export async function syncMcpConnectorToolsApi(connectorId: string): Promise<McpConnectorItem> {
  const res = await fetch(
    `${API_BASE}/mcp-connectors/${encodeURIComponent(connectorId)}/sync-tools`,
    {
      method: 'POST',
      headers: authHeaders(),
    },
  );
  if (!res.ok) throw new Error(await parseErrorMessage(res, '同步远端工具失败'));
  return res.json();
}

export async function deleteMcpConnectorApi(
  connectorId: string,
): Promise<{ ok: boolean; deleted_id: string }> {
  const res = await fetch(`${API_BASE}/mcp-connectors/${encodeURIComponent(connectorId)}`, {
    method: 'DELETE',
    headers: authHeaders(),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '删除连接器失败'));
  return res.json();
}
