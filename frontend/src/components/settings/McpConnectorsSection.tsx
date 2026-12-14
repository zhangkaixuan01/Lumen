import { useEffect, useMemo, useRef, useState } from 'react';
import {
  AlertCircle,
  Check,
  ChevronDown,
  ChevronRight,
  Eye,
  EyeOff,
  Loader2,
  Pencil,
  Plug,
  Plus,
  RefreshCw,
  RotateCcw,
  ShieldAlert,
  Trash2,
  Wrench,
} from 'lucide-react';
import {
  type McpAuthType,
  type McpConnectorItem,
  type McpConnectorPreset,
  type McpConnectorUpdatePayload,
  type McpPermissionMode,
  type McpToolAccessKind,
  type McpToolSnapshotItem,
  type McpTransportKind,
  type McpTransportProbeKind,
  probeMcpConnectorApi,
} from '@/api/mcpConnectors';
import {
  Badge,
  Button,
  EmptyState,
  HelpTip,
  IconButton,
  Input,
  SegmentedControl,
  type SegmentedOption,
  Switch,
} from '@/components/ui';
import { useEscapeLayer } from '@/hooks/useEscapeLayer';
import { LAYERS } from '@/lib/layers';
import { useMcpConnectorsStore } from '@/store/useMcpConnectorsStore';

const PANEL_CLS = 'rounded-[16px] border border-line bg-panel p-5 shadow-lm-sm sm:p-6';

const TRANSPORT_OPTIONS: readonly SegmentedOption<McpTransportProbeKind>[] = [
  { value: 'auto', label: '自动识别' },
  { value: 'streamable_http', label: 'Streamable HTTP' },
  { value: 'sse', label: 'SSE' },
];

const AUTH_OPTIONS: readonly SegmentedOption<McpAuthType>[] = [
  { value: 'bearer', label: 'Bearer 密钥' },
  { value: 'api_key_header', label: '自定义 Header' },
  { value: 'none', label: '免认证' },
];

const PERMISSION_OPTIONS: readonly SegmentedOption<McpPermissionMode>[] = [
  { value: 'read_only', label: '只读沙箱' },
  { value: 'confirm_writes', label: '写入需确认' },
  { value: 'auto', label: '全自动' },
];

const DEFAULT_PRESETS: readonly McpConnectorPreset[] = [
  {
    key: 'feishu',
    name: '飞书开放平台',
    slug: 'feishu',
    transport: 'streamable_http',
    auth_type: 'bearer',
    permission_mode: 'confirm_writes',
    endpoint_placeholder: 'https://mcp.feishu.cn/mcp',
  },
  {
    key: 'notion',
    name: 'Notion',
    slug: 'notion',
    transport: 'streamable_http',
    auth_type: 'bearer',
    permission_mode: 'confirm_writes',
    endpoint_placeholder: 'https://mcp.notion.com/mcp',
  },
  {
    key: 'firecrawl',
    name: 'Firecrawl 网页抓取',
    slug: 'firecrawl',
    transport: 'streamable_http',
    auth_type: 'bearer',
    permission_mode: 'read_only',
    endpoint_placeholder: 'https://mcp.firecrawl.dev/mcp',
  },
  {
    key: 'figma',
    name: 'Figma 设计稿',
    slug: 'figma',
    transport: 'streamable_http',
    auth_type: 'bearer',
    permission_mode: 'read_only',
    endpoint_placeholder: 'https://mcp.figma.com/mcp',
  },
  {
    key: 'bailian',
    name: '阿里云百炼 MCP',
    slug: 'bailian_mcp',
    transport: 'sse',
    auth_type: 'bearer',
    permission_mode: 'confirm_writes',
    endpoint_placeholder: 'https://dashscope.aliyuncs.com/api/v1/mcps/your-server/sse',
  },
  {
    key: 'modelscope',
    name: '魔搭 ModelScope',
    slug: 'modelscope_mcp',
    transport: 'sse',
    auth_type: 'bearer',
    permission_mode: 'confirm_writes',
    endpoint_placeholder: 'https://mcp.api-inference.modelscope.net/your-id/sse',
  },
  {
    key: 'custom',
    name: '自定义连接器',
    slug: 'custom_mcp',
    transport: 'streamable_http',
    auth_type: 'bearer',
    permission_mode: 'confirm_writes',
    endpoint_placeholder: 'https://example.com/mcp',
  },
];

interface HeaderPair {
  id: string;
  key: string;
  originalKey?: string;
  value: string;
  maskedPlaceholder?: string;
  touched: boolean;
}

interface EditorDraft {
  editingId: string | null;
  presetKey: string | null;
  name: string;
  slug: string;
  endpointUrl: string;
  originalEndpointUrl: string;
  lastProbedUrl: string | null;
  endpointPlaceholder: string;
  transport: McpTransportProbeKind;
  detectedTransport: McpTransportKind | null;
  authType: McpAuthType;
  authHeaderName: string;
  authToken: string;
  hasSavedAuthToken: boolean;
  savedAuthTokenMasked: string;
  clearSavedAuthToken: boolean;
  credentialCorrupted: boolean;
  permissionMode: McpPermissionMode;
  isEnabled: boolean;
  customHeaders: HeaderPair[];
  customHeadersDirty: boolean;
  tools: McpToolSnapshotItem[];
  enabledToolNames: string[];
}

function makeUniqueSlug(base: string, existingSlugs: Set<string>): string {
  const clean =
    base
      .toLowerCase()
      .replace(/[^a-z0-9_-]/g, '_')
      .replace(/^[^a-z]+/, '')
      .slice(0, 28) || 'mcp_server';
  if (!existingSlugs.has(clean)) return clean;
  for (let i = 2; i <= 20; i += 1) {
    const cand = `${clean}_${i}`;
    if (!existingSlugs.has(cand)) return cand;
  }
  return `${clean}_${Date.now().toString(36).slice(-4)}`;
}

function formatPermissionBadge(mode: McpPermissionMode): {
  label: string;
  tone: 'neutral' | 'accent' | 'warn';
} {
  if (mode === 'read_only') return { label: '只读', tone: 'neutral' };
  if (mode === 'auto') return { label: '全自动', tone: 'warn' };
  return { label: '写入确认', tone: 'accent' };
}

function extractUrlOriginKey(rawUrl: string): string | null {
  try {
    const u = new URL(rawUrl.trim());
    const proto = u.protocol.toLowerCase();
    const host = u.hostname.toLowerCase();
    const port = u.port || (proto === 'https:' ? '443' : proto === 'http:' ? '80' : '');
    return `${proto}//${host}:${port}`;
  } catch {
    return null;
  }
}

function hasEndpointOriginChanged(originalUrl: string, currentUrl: string): boolean {
  if (!originalUrl.trim()) return false;
  const oldKey = extractUrlOriginKey(originalUrl);
  const newKey = extractUrlOriginKey(currentUrl);
  if (!oldKey || !newKey) return originalUrl.trim() !== currentUrl.trim();
  return oldKey !== newKey;
}

function resolveDraftCustomHeaders(
  d: EditorDraft,
  targetUrl: string,
): { headers: Record<string, string> | undefined; error?: string } {
  if (!d.editingId) {
    const out: Record<string, string> = {};
    for (const p of d.customHeaders) {
      const k = p.key.trim();
      if (k) out[k] = p.value.trim();
    }
    return { headers: out };
  }

  const originChanged = hasEndpointOriginChanged(d.originalEndpointUrl, targetUrl);
  const hasUntouchedSaved = d.customHeaders.some(
    (p) => Boolean(p.key.trim()) && !p.touched && Boolean(p.maskedPlaceholder),
  );
  if (originChanged && hasUntouchedSaved) {
    return {
      headers: undefined,
      error: '修改连接器目标域名或端口时，请重新填写或移除已保存的附加请求头密钥',
    };
  }

  const anyHeaderModified = d.customHeadersDirty || d.customHeaders.some((p) => p.touched);
  if (!anyHeaderModified) {
    return { headers: undefined };
  }

  const out: Record<string, string> = {};
  for (const p of d.customHeaders) {
    const k = p.key.trim();
    if (!k) continue;
    if (!p.touched && p.maskedPlaceholder && !originChanged) {
      out[k] = p.maskedPlaceholder;
    } else {
      out[k] = p.value.trim();
    }
  }
  return { headers: out };
}

function buildToolAccessOverrides(
  tools: McpToolSnapshotItem[],
): Record<string, McpToolAccessKind> | undefined {
  const overrides: Record<string, McpToolAccessKind> = {};
  for (const t of tools) {
    if (t.user_overridden) {
      overrides[t.name] = t.access_kind;
    }
  }
  return Object.keys(overrides).length > 0 ? overrides : undefined;
}

export interface McpConnectorsSectionProps {
  onBusyChange?: (busy: boolean) => void;
}

export default function McpConnectorsSection({ onBusyChange }: McpConnectorsSectionProps) {
  const connectors = useMcpConnectorsStore((s) => s.connectors);
  const storePresets = useMcpConnectorsStore((s) => s.presets);
  const limits = useMcpConnectorsStore((s) => s.limits);
  const loading = useMcpConnectorsStore((s) => s.loading);
  const loadError = useMcpConnectorsStore((s) => s.error);
  const togglingIds = useMcpConnectorsStore((s) => s.togglingIds);
  const ensureLoaded = useMcpConnectorsStore((s) => s.ensureLoaded);
  const toggleEnabled = useMcpConnectorsStore((s) => s.toggleEnabled);
  const createConnector = useMcpConnectorsStore((s) => s.createConnector);
  const updateConnector = useMcpConnectorsStore((s) => s.updateConnector);
  const syncConnectorTools = useMcpConnectorsStore((s) => s.syncConnectorTools);
  const deleteConnector = useMcpConnectorsStore((s) => s.deleteConnector);

  const [draft, setDraft] = useState<EditorDraft | null>(null);
  const [showToken, setShowToken] = useState(false);
  const [showCustomHeaders, setShowCustomHeaders] = useState(false);
  const [probing, setProbing] = useState(false);
  const [probeBanner, setProbeBanner] = useState<{
    ok: boolean;
    text: string;
  } | null>(null);
  const [saving, setSaving] = useState(false);
  const [formError, setFormError] = useState('');
  const [actionError, setActionError] = useState('');
  const [expandedId, setExpandedId] = useState<string | null>(null);
  const [syncingId, setSyncingId] = useState<string | null>(null);
  const [deletingId, setDeletingId] = useState<string | null>(null);
  const [confirmDeleteId, setConfirmDeleteId] = useState<string | null>(null);
  const [updatingToolIds, setUpdatingToolIds] = useState<Record<string, boolean>>({});
  const updatingToolIdsRef = useRef<Record<string, boolean>>({});

  const isBusy = saving || probing;
  useEffect(() => {
    onBusyChange?.(isBusy);
    return () => {
      onBusyChange?.(false);
    };
  }, [isBusy, onBusyChange]);

  useEscapeLayer(
    Boolean(draft),
    () => {
      if (!saving && !probing) {
        setDraft(null);
        setProbeBanner(null);
        setFormError('');
      }
      return true;
    },
    LAYERS.SETTINGS + 1,
  );

  useEscapeLayer(
    Boolean(!draft && confirmDeleteId),
    () => {
      if (!deletingId) {
        setConfirmDeleteId(null);
      }
      return true;
    },
    LAYERS.SETTINGS + 1,
  );

  useEffect(() => {
    void ensureLoaded();
  }, [ensureLoaded]);

  const presets = storePresets.length > 0 ? storePresets : DEFAULT_PRESETS;
  const enabledCount = useMemo(
    () => connectors.filter((c) => c.is_enabled).length,
    [connectors],
  );

  const openCreateFromPreset = (preset: McpConnectorPreset) => {
    const existingSlugs = new Set(connectors.map((c) => c.slug));
    setDraft({
      editingId: null,
      presetKey: preset.key,
      name: preset.key === 'custom' ? '' : preset.name,
      slug: makeUniqueSlug(preset.slug, existingSlugs),
      endpointUrl: '',
      originalEndpointUrl: '',
      lastProbedUrl: null,
      endpointPlaceholder: preset.endpoint_placeholder,
      transport: 'auto',
      detectedTransport: preset.transport,
      authType: preset.auth_type,
      authHeaderName: 'X-API-Key',
      authToken: '',
      hasSavedAuthToken: false,
      savedAuthTokenMasked: '',
      clearSavedAuthToken: false,
      credentialCorrupted: false,
      permissionMode: preset.permission_mode,
      isEnabled: enabledCount < limits.max_enabled,
      customHeaders: [],
      customHeadersDirty: false,
      tools: [],
      enabledToolNames: [],
    });
    setShowToken(false);
    setShowCustomHeaders(false);
    setProbeBanner(null);
    setFormError('');
  };

  const openEditConnector = (item: McpConnectorItem) => {
    const hdrPairs: HeaderPair[] = Object.entries(item.custom_headers_masked || {}).map(
      ([k, v], idx) => ({
        id: `hdr_${idx}_${k}`,
        key: k,
        originalKey: k,
        value: '',
        maskedPlaceholder: v || '••••••••',
        touched: false,
      }),
    );
    const trimmedUrl = item.endpoint_url.trim();
    setDraft({
      editingId: item.id,
      presetKey: item.preset_key,
      name: item.name,
      slug: item.slug,
      endpointUrl: item.endpoint_url,
      originalEndpointUrl: trimmedUrl,
      lastProbedUrl: item.tools.length > 0 ? trimmedUrl : null,
      endpointPlaceholder: 'https://example.com/mcp',
      transport: item.transport,
      detectedTransport: item.transport,
      authType: item.auth_type,
      authHeaderName: item.auth_header_name || 'X-API-Key',
      authToken: '',
      hasSavedAuthToken: item.has_auth_token,
      savedAuthTokenMasked: item.auth_token_masked || '',
      clearSavedAuthToken: false,
      credentialCorrupted: item.credential_corrupted,
      permissionMode: item.permission_mode,
      isEnabled: item.is_enabled,
      customHeaders: hdrPairs,
      customHeadersDirty: false,
      tools: item.tools.map((t) => ({ ...t })),
      enabledToolNames: [...item.enabled_tool_names],
    });
    setShowToken(false);
    setShowCustomHeaders(hdrPairs.length > 0);
    setProbeBanner(null);
    setFormError('');
  };

  const resolveProbeAuthToken = (d: EditorDraft): string | null => {
    if (d.authType === 'none') return null;
    const typed = d.authToken.trim();
    if (typed) return typed;
    if (d.editingId && d.clearSavedAuthToken) return '';
    return null;
  };

  const handleProbeDraft = async () => {
    if (!draft || probing || saving) return;
    const cleanUrl = draft.endpointUrl.trim();
    if (!cleanUrl) {
      setFormError('请先填写远端 HTTPS 服务地址');
      return;
    }
    const resolvedHeaders = resolveDraftCustomHeaders(draft, cleanUrl);
    if (resolvedHeaders.error) {
      setFormError(resolvedHeaders.error);
      return;
    }

    setProbing(true);
    setFormError('');
    setProbeBanner(null);
    try {
      const res = await probeMcpConnectorApi({
        endpoint_url: cleanUrl,
        transport: draft.transport,
        auth_type: draft.authType,
        auth_header_name: draft.authType === 'api_key_header' ? draft.authHeaderName.trim() : null,
        auth_token: resolveProbeAuthToken(draft),
        ...(resolvedHeaders.headers !== undefined
          ? { custom_headers: resolvedHeaders.headers }
          : {}),
        connector_id: draft.editingId,
      });

      const prevEnabledSet = new Set(draft.enabledToolNames);
      const prevToolNames = new Set(draft.tools.map((p) => p.name));
      const sameEndpointAsTools =
        draft.tools.length > 0 &&
        cleanUrl === (draft.lastProbedUrl ?? draft.originalEndpointUrl);
      const nextEnabled = res.tools
        .filter((t) => {
          if (draft.permissionMode === 'read_only' && t.access_kind !== 'read') return false;
          if (sameEndpointAsTools) {
            return prevEnabledSet.has(t.name) || !prevToolNames.has(t.name);
          }
          return true;
        })
        .map((t) => t.name);

      const normalizedTrimmed = res.normalized_url.trim();
      setDraft((prev) =>
        prev
          ? {
              ...prev,
              endpointUrl: res.normalized_url,
              lastProbedUrl: normalizedTrimmed,
              detectedTransport: res.detected_transport,
              transport: res.detected_transport,
              tools: res.tools,
              enabledToolNames: nextEnabled,
            }
          : prev,
      );
      const protoLabel = res.detected_transport === 'sse' ? 'SSE' : 'Streamable HTTP';
      const droppedSuffix =
        res.dropped_tool_count > 0
          ? `（已过滤 ${res.dropped_tool_count} 个超限或非标工具）`
          : '';
      setProbeBanner({
        ok: true,
        text: `连通成功 · ${protoLabel} · ${res.latency_ms}ms · 发现 ${res.tools.length} 个工具${droppedSuffix}`,
      });
    } catch (err) {
      setProbeBanner({
        ok: false,
        text: err instanceof Error ? err.message : '连接测试失败',
      });
    } finally {
      setProbing(false);
    }
  };

  const handleSaveDraft = async () => {
    if (!draft || saving || probing) return;
    const cleanName = draft.name.trim();
    const cleanSlug = draft.slug.trim().toLowerCase();
    const cleanUrl = draft.endpointUrl.trim();
    if (!cleanName) {
      setFormError('请填写连接器名称');
      return;
    }
    if (!/^[a-z][a-z0-9_-]{1,31}$/.test(cleanSlug)) {
      setFormError('标识须以小写字母开头，仅含小写字母、数字、下划线或连字符（2~32 位）');
      return;
    }
    if (!cleanUrl) {
      setFormError('请填写远端 HTTPS 服务地址');
      return;
    }

    const resolvedHeaders = resolveDraftCustomHeaders(draft, cleanUrl);
    if (resolvedHeaders.error) {
      setFormError(resolvedHeaders.error);
      return;
    }

    setSaving(true);
    setFormError('');
    try {
      let finalUrl = cleanUrl;
      let toolsToSave = draft.tools;
      let enabledToSave = draft.enabledToolNames;
      let resolvedTransport: McpTransportKind =
        draft.transport === 'auto'
          ? draft.detectedTransport ||
            (cleanUrl.toLowerCase().endsWith('/sse') ? 'sse' : 'streamable_http')
          : draft.transport;

      const needsAutoProbe = !draft.editingId
        ? toolsToSave.length === 0 ||
          (draft.lastProbedUrl !== null && cleanUrl !== draft.lastProbedUrl)
        : toolsToSave.length === 0 ||
          (cleanUrl !== draft.originalEndpointUrl && cleanUrl !== draft.lastProbedUrl) ||
          (draft.lastProbedUrl !== null && cleanUrl !== draft.lastProbedUrl);

      if (needsAutoProbe) {
        const probeRes = await probeMcpConnectorApi({
          endpoint_url: cleanUrl,
          transport: draft.transport,
          auth_type: draft.authType,
          auth_header_name:
            draft.authType === 'api_key_header' ? draft.authHeaderName.trim() : null,
          auth_token: resolveProbeAuthToken(draft),
          ...(resolvedHeaders.headers !== undefined
            ? { custom_headers: resolvedHeaders.headers }
            : {}),
          connector_id: draft.editingId,
        });
        finalUrl = probeRes.normalized_url;
        toolsToSave = probeRes.tools;
        resolvedTransport = probeRes.detected_transport;
        enabledToSave = probeRes.tools
          .filter((t) => draft.permissionMode !== 'read_only' || t.access_kind === 'read')
          .map((t) => t.name);

        const normalizedTrimmed = probeRes.normalized_url.trim();
        setDraft((prev) =>
          prev
            ? {
                ...prev,
                endpointUrl: probeRes.normalized_url,
                lastProbedUrl: normalizedTrimmed,
                detectedTransport: probeRes.detected_transport,
                transport: probeRes.detected_transport,
                tools: probeRes.tools,
                enabledToolNames: enabledToSave,
              }
            : prev,
        );
      }

      const toolAccessOverrides = buildToolAccessOverrides(toolsToSave);

      if (draft.editingId) {
        const typedToken = draft.authToken.trim();
        const patchPayload: McpConnectorUpdatePayload = {
          name: cleanName,
          slug: cleanSlug,
          preset_key: draft.presetKey,
          transport: resolvedTransport,
          endpoint_url: finalUrl,
          auth_type: draft.authType,
          auth_header_name:
            draft.authType === 'api_key_header' ? draft.authHeaderName.trim() : null,
          permission_mode: draft.permissionMode,
          is_enabled: draft.isEnabled,
          tools_snapshot: toolsToSave,
          enabled_tool_names: enabledToSave,
          ...(toolAccessOverrides ? { tool_access_overrides: toolAccessOverrides } : {}),
        };
        if (draft.authType !== 'none') {
          if (typedToken) {
            patchPayload.auth_token = typedToken;
          } else if (draft.clearSavedAuthToken) {
            patchPayload.auth_token = '';
          }
        }
        if (resolvedHeaders.headers !== undefined) {
          patchPayload.custom_headers = resolvedHeaders.headers;
        }
        await updateConnector(draft.editingId, patchPayload);
      } else {
        await createConnector({
          name: cleanName,
          slug: cleanSlug,
          preset_key: draft.presetKey,
          transport: resolvedTransport,
          endpoint_url: finalUrl,
          auth_type: draft.authType,
          auth_header_name:
            draft.authType === 'api_key_header' ? draft.authHeaderName.trim() : null,
          auth_token: draft.authType === 'none' ? null : draft.authToken.trim() || null,
          custom_headers: resolvedHeaders.headers ?? {},
          permission_mode: draft.permissionMode,
          is_enabled: draft.isEnabled,
          tools_snapshot: toolsToSave,
          enabled_tool_names: enabledToSave,
          ...(toolAccessOverrides ? { tool_access_overrides: toolAccessOverrides } : {}),
        });
      }
      setDraft(null);
      setProbeBanner(null);
    } catch (err) {
      setFormError(err instanceof Error ? err.message : '保存连接器失败');
    } finally {
      setSaving(false);
    }
  };

  const handleToggleItemEnabled = async (item: McpConnectorItem, next: boolean) => {
    setActionError('');
    try {
      await toggleEnabled(item.id, next);
    } catch (err) {
      setActionError(err instanceof Error ? err.message : '切换状态失败');
    }
  };

  const handleSyncTools = async (item: McpConnectorItem) => {
    if (syncingId) return;
    setSyncingId(item.id);
    setActionError('');
    try {
      await syncConnectorTools(item.id);
      setExpandedId(item.id);
    } catch (err) {
      setActionError(err instanceof Error ? err.message : '同步工具失败');
    } finally {
      setSyncingId(null);
    }
  };

  const handleToggleSavedTool = async (
    connectorId: string,
    toolName: string,
    checked: boolean,
  ) => {
    if (updatingToolIdsRef.current[connectorId]) return;
    const latest = useMcpConnectorsStore
      .getState()
      .connectors.find((c) => c.id === connectorId);
    if (!latest) return;

    updatingToolIdsRef.current[connectorId] = true;
    setUpdatingToolIds((prev) => ({ ...prev, [connectorId]: true }));
    setActionError('');
    const nextNames = checked
      ? Array.from(new Set([...latest.enabled_tool_names, toolName]))
      : latest.enabled_tool_names.filter((n) => n !== toolName);
    try {
      await updateConnector(connectorId, { enabled_tool_names: nextNames });
    } catch (err) {
      setActionError(err instanceof Error ? err.message : '更新工具开关失败');
    } finally {
      delete updatingToolIdsRef.current[connectorId];
      setUpdatingToolIds((prev) => {
        const next = { ...prev };
        delete next[connectorId];
        return next;
      });
    }
  };

  const handleFlipSavedToolAccess = async (connectorId: string, toolName: string) => {
    if (updatingToolIdsRef.current[connectorId]) return;
    const latest = useMcpConnectorsStore
      .getState()
      .connectors.find((c) => c.id === connectorId);
    const latestTool = latest?.tools.find((t) => t.name === toolName);
    if (!latest || !latestTool) return;

    updatingToolIdsRef.current[connectorId] = true;
    setUpdatingToolIds((prev) => ({ ...prev, [connectorId]: true }));
    setActionError('');
    const nextKind: McpToolAccessKind = latestTool.access_kind === 'read' ? 'write' : 'read';
    try {
      await updateConnector(connectorId, {
        tool_access_overrides: { [toolName]: nextKind },
      });
    } catch (err) {
      setActionError(err instanceof Error ? err.message : '切换读写分类失败');
    } finally {
      delete updatingToolIdsRef.current[connectorId];
      setUpdatingToolIds((prev) => {
        const next = { ...prev };
        delete next[connectorId];
        return next;
      });
    }
  };

  const handleDelete = async (id: string) => {
    if (deletingId) return;
    setDeletingId(id);
    setActionError('');
    try {
      await deleteConnector(id);
      setConfirmDeleteId(null);
      if (expandedId === id) setExpandedId(null);
    } catch (err) {
      setActionError(err instanceof Error ? err.message : '删除失败');
    } finally {
      setDeletingId(null);
    }
  };

  if (draft) {
    const authTokenPlaceholder =
      draft.hasSavedAuthToken && !draft.clearSavedAuthToken
        ? draft.credentialCorrupted
          ? '已存密钥无法解密，请重新粘贴新密钥'
          : draft.savedAuthTokenMasked
            ? `已保存 ${draft.savedAuthTokenMasked}（留空保持不变）`
            : '已保存密钥（留空保持不变）'
        : draft.clearSavedAuthToken
          ? '保存后将清除已存密钥'
          : draft.authType === 'bearer'
            ? '粘贴 Bearer Token / API Key'
            : '粘贴密钥值';

    return (
      <div className={`${PANEL_CLS} space-y-4`}>
        <div className="flex items-center justify-between gap-3">
          <div className="flex items-center gap-2">
            <Plug className="h-4 w-4 text-accent" strokeWidth={1.8} />
            <h3 className="text-[14px] font-semibold text-fg">
              {draft.editingId ? '编辑 MCP 连接器' : '添加 MCP 连接器'}
            </h3>
          </div>
          <Button
            variant="ghost"
            size="sm"
            disabled={saving || probing}
            onClick={() => {
              setDraft(null);
              setProbeBanner(null);
              setFormError('');
            }}
          >
            返回列表
          </Button>
        </div>

        <div className="grid grid-cols-1 gap-3.5 sm:grid-cols-2">
          <div>
            <label
              htmlFor="mcp-connector-name"
              className="mb-1.5 block text-[12px] font-medium text-fg-muted"
            >
              名称 <span className="text-danger">*</span>
            </label>
            <Input
              id="mcp-connector-name"
              value={draft.name}
              onChange={(e) => setDraft({ ...draft, name: e.target.value })}
              placeholder="如：飞书文档"
              maxLength={80}
            />
          </div>

          <div>
            <div className="mb-1.5 flex items-center gap-1.5 text-[12px] font-medium text-fg-muted">
              <label htmlFor="mcp-connector-slug">
                英文标识 (slug) <span className="text-danger">*</span>
              </label>
              <HelpTip label="Agent 调用连接器时使用的唯一短标识，仅支持小写字母、数字、下划线或连字符。" />
            </div>
            <Input
              id="mcp-connector-slug"
              value={draft.slug}
              onChange={(e) =>
                setDraft({
                  ...draft,
                  slug: e.target.value.toLowerCase().replace(/[^a-z0-9_-]/g, ''),
                })
              }
              placeholder="feishu"
              maxLength={32}
              className="font-mono"
            />
          </div>
        </div>

        <div>
          <div className="mb-1.5 flex items-center justify-between gap-2">
            <label
              htmlFor="mcp-connector-endpoint"
              className="text-[12px] font-medium text-fg-muted"
            >
              远端 HTTPS 服务地址 <span className="text-danger">*</span>
            </label>
            <span className="text-[11px] text-fg-faint">不支持本地 stdio 命令行</span>
          </div>
          <Input
            id="mcp-connector-endpoint"
            value={draft.endpointUrl}
            onChange={(e) => setDraft({ ...draft, endpointUrl: e.target.value })}
            placeholder={draft.endpointPlaceholder}
            className="font-mono text-[12.5px]"
          />
        </div>

        <div className="grid grid-cols-1 gap-3.5 sm:grid-cols-2">
          <div>
            <div className="mb-1.5 text-[12px] font-medium text-fg-muted">传输协议</div>
            <SegmentedControl
              value={draft.transport}
              onChange={(val) => setDraft({ ...draft, transport: val })}
              options={TRANSPORT_OPTIONS}
            />
          </div>

          <div>
            <div className="mb-1.5 flex items-center gap-1.5 text-[12px] font-medium text-fg-muted">
              <span>执行权限</span>
              <HelpTip label="只读沙箱：禁止一切写入类工具；写入需确认（推荐）：拉取资料自动执行，向外部写入数据时弹出聊天确认卡片；全自动：所有勾选工具免确认执行。" />
            </div>
            <SegmentedControl
              value={draft.permissionMode}
              onChange={(mode) =>
                setDraft((prev) => {
                  if (!prev) return prev;
                  const nextEnabled =
                    mode === 'read_only'
                      ? prev.enabledToolNames.filter((nm) =>
                          prev.tools.some((t) => t.name === nm && t.access_kind === 'read'),
                        )
                      : prev.enabledToolNames;
                  return { ...prev, permissionMode: mode, enabledToolNames: nextEnabled };
                })
              }
              options={PERMISSION_OPTIONS}
            />
          </div>
        </div>

        <div className="space-y-3 rounded-[12px] border border-line bg-control/30 p-3.5">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <span className="text-[12px] font-medium text-fg-muted">认证方式</span>
            <SegmentedControl
              value={draft.authType}
              onChange={(authType) => setDraft({ ...draft, authType })}
              options={AUTH_OPTIONS}
            />
          </div>

          {draft.authType !== 'none' && (
            <div className="space-y-2">
              <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-3">
                {draft.authType === 'api_key_header' && (
                  <div className="sm:col-span-1">
                    <Input
                      id="mcp-connector-auth-header"
                      aria-label="认证请求头名称"
                      value={draft.authHeaderName}
                      onChange={(e) => setDraft({ ...draft, authHeaderName: e.target.value })}
                      placeholder="X-API-Key"
                      className="font-mono text-[12px]"
                    />
                  </div>
                )}
                <div
                  className={`flex items-center gap-2 ${
                    draft.authType === 'api_key_header' ? 'sm:col-span-2' : 'sm:col-span-3'
                  }`}
                >
                  <div className="relative min-w-0 flex-1">
                    <Input
                      id="mcp-connector-auth-token"
                      aria-label="认证密钥"
                      type={showToken ? 'text' : 'password'}
                      autoComplete="new-password"
                      data-1p-ignore="true"
                      data-lpignore="true"
                      spellCheck={false}
                      value={draft.authToken}
                      onChange={(e) => {
                        const val = e.target.value;
                        setDraft({
                          ...draft,
                          authToken: val,
                          clearSavedAuthToken:
                            val.trim().length > 0 ? false : draft.clearSavedAuthToken,
                        });
                      }}
                      placeholder={authTokenPlaceholder}
                      className="pr-9 font-mono text-[12px] placeholder:font-sans"
                    />
                    <button
                      type="button"
                      onClick={() => setShowToken((v) => !v)}
                      aria-label={showToken ? '隐藏密钥' : '显示密钥'}
                      className="absolute top-1/2 right-2.5 -translate-y-1/2 text-fg-faint hover:text-fg cursor-pointer"
                    >
                      {showToken ? (
                        <EyeOff className="h-3.5 w-3.5" />
                      ) : (
                        <Eye className="h-3.5 w-3.5" />
                      )}
                    </button>
                  </div>

                  {draft.editingId && draft.hasSavedAuthToken && (
                    draft.clearSavedAuthToken ? (
                      <button
                        type="button"
                        onClick={() =>
                          setDraft({
                            ...draft,
                            clearSavedAuthToken: false,
                          })
                        }
                        className="inline-flex h-8 shrink-0 items-center gap-1 rounded-[9px] border border-line bg-panel px-2.5 text-[11.5px] font-medium text-accent transition-colors hover:border-line-strong hover:bg-hover cursor-pointer"
                      >
                        <RotateCcw className="h-3 w-3" />
                        <span>恢复保留</span>
                      </button>
                    ) : (
                      <button
                        type="button"
                        onClick={() =>
                          setDraft({
                            ...draft,
                            authToken: '',
                            clearSavedAuthToken: true,
                          })
                        }
                        className="inline-flex h-8 shrink-0 items-center gap-1 rounded-[9px] border border-line bg-panel px-2.5 text-[11.5px] font-medium text-fg-muted transition-colors hover:border-danger/35 hover:bg-danger/10 hover:text-danger cursor-pointer"
                      >
                        <Trash2 className="h-3 w-3" />
                        <span>清除已存密钥</span>
                      </button>
                    )
                  )}
                </div>
              </div>
            </div>
          )}

          <div>
            <button
              type="button"
              onClick={() => setShowCustomHeaders((v) => !v)}
              className="inline-flex items-center gap-1 text-[11.5px] font-medium text-fg-muted hover:text-fg cursor-pointer"
            >
              {showCustomHeaders ? (
                <ChevronDown className="h-3.5 w-3.5" />
              ) : (
                <ChevronRight className="h-3.5 w-3.5" />
              )}
              <span>附加请求头 ({draft.customHeaders.length})</span>
            </button>

            {showCustomHeaders && (
              <div className="mt-2 space-y-2">
                {draft.customHeaders.map((pair, idx) => {
                  const hasUntouchedSavedVal = Boolean(pair.maskedPlaceholder) && !pair.touched;
                  const hdrPlaceholder = hasUntouchedSavedVal
                    ? `已保存 ${pair.maskedPlaceholder}（留空保持不变）`
                    : 'Header 值（加密存储）';
                  return (
                    <div key={pair.id} className="flex items-center gap-2">
                      <Input
                        aria-label={`附加请求头 ${idx + 1} 名称`}
                        value={pair.key}
                        onChange={(e) => {
                          const nextKey = e.target.value;
                          const renamedSavedKey = Boolean(
                            pair.originalKey && nextKey.trim() !== pair.originalKey,
                          );
                          const next = [...draft.customHeaders];
                          next[idx] = {
                            ...pair,
                            key: nextKey,
                            ...(renamedSavedKey
                              ? { maskedPlaceholder: undefined, touched: true }
                              : {}),
                          };
                          setDraft({
                            ...draft,
                            customHeaders: next,
                            customHeadersDirty: true,
                          });
                        }}
                        placeholder="Header 名"
                        className="w-40 shrink-0 font-mono text-[12px]"
                      />
                      <Input
                        aria-label={`附加请求头 ${idx + 1} 值`}
                        type="password"
                        autoComplete="new-password"
                        data-1p-ignore="true"
                        data-lpignore="true"
                        spellCheck={false}
                        value={pair.value}
                        onChange={(e) => {
                          const next = [...draft.customHeaders];
                          next[idx] = {
                            ...pair,
                            value: e.target.value,
                            touched: true,
                          };
                          setDraft({
                            ...draft,
                            customHeaders: next,
                            customHeadersDirty: true,
                          });
                        }}
                        placeholder={hdrPlaceholder}
                        className="flex-1 font-mono text-[12px] placeholder:font-sans"
                      />
                      {pair.touched && pair.maskedPlaceholder && !pair.value && (
                        <button
                          type="button"
                          title="恢复已存请求头值"
                          onClick={() => {
                            const next = [...draft.customHeaders];
                            next[idx] = { ...pair, value: '', touched: false };
                            setDraft({ ...draft, customHeaders: next });
                          }}
                          className="shrink-0 rounded-[6px] px-1.5 py-1 text-[11px] font-medium text-accent hover:bg-hover cursor-pointer"
                        >
                          恢复保留
                        </button>
                      )}
                      <IconButton
                        size="sm"
                        aria-label="移除请求头"
                        onClick={() =>
                          setDraft({
                            ...draft,
                            customHeaders: draft.customHeaders.filter((_, i) => i !== idx),
                            customHeadersDirty: true,
                          })
                        }
                      >
                        <Trash2 className="h-3.5 w-3.5" />
                      </IconButton>
                    </div>
                  );
                })}
                {draft.customHeaders.length < 8 && (
                  <button
                    type="button"
                    onClick={() =>
                      setDraft({
                        ...draft,
                        customHeaders: [
                          ...draft.customHeaders,
                          { id: `hdr_${Date.now()}`, key: '', value: '', touched: true },
                        ],
                        customHeadersDirty: true,
                      })
                    }
                    className="inline-flex items-center gap-1 rounded-[7px] border border-line bg-panel px-2.5 py-1 text-[11.5px] font-medium text-fg-muted hover:border-line-strong hover:text-fg cursor-pointer"
                  >
                    <Plus className="h-3 w-3" />
                    <span>添加 Header</span>
                  </button>
                )}
              </div>
            )}
          </div>
        </div>

        {probeBanner && (
          <div
            className={`flex items-center gap-2 rounded-[10px] border px-3 py-2 text-[12px] ${
              probeBanner.ok
                ? 'border-ok/30 bg-ok/10 text-ok'
                : 'border-danger/30 bg-danger/10 text-danger'
            }`}
          >
            {probeBanner.ok ? (
              <Check className="h-3.5 w-3.5 shrink-0" />
            ) : (
              <AlertCircle className="h-3.5 w-3.5 shrink-0" />
            )}
            <span className="min-w-0 flex-1 break-words">{probeBanner.text}</span>
          </div>
        )}

        {draft.tools.length > 0 && (
          <div className="rounded-[12px] border border-line bg-control/25 p-3">
            <div className="mb-2 flex items-center justify-between text-[12px]">
              <span className="font-medium text-fg">
                可用工具 ({draft.enabledToolNames.length}/{draft.tools.length})
              </span>
              <span className="text-[11px] text-fg-faint">点击右侧徽章可切换读/写分类</span>
            </div>
            <div className="max-h-48 space-y-1.5 overflow-y-auto pr-1">
              {draft.tools.map((t, tIdx) => {
                const blockedByReadOnly =
                  draft.permissionMode === 'read_only' && t.access_kind !== 'read';
                const checked = !blockedByReadOnly && draft.enabledToolNames.includes(t.name);
                const checkboxId = `mcp-draft-tool-${tIdx}`;
                return (
                  <div
                    key={t.name}
                    className="flex items-center justify-between gap-2 rounded-[8px] border border-line/70 bg-panel px-2.5 py-1.5 text-[12px]"
                  >
                    <label
                      htmlFor={checkboxId}
                      className={`flex min-w-0 flex-1 items-center gap-2 ${
                        blockedByReadOnly ? 'opacity-50 cursor-not-allowed' : 'cursor-pointer'
                      }`}
                    >
                      <input
                        id={checkboxId}
                        type="checkbox"
                        checked={checked}
                        disabled={blockedByReadOnly}
                        onChange={(e) => {
                          const nextNames = e.target.checked
                            ? Array.from(new Set([...draft.enabledToolNames, t.name]))
                            : draft.enabledToolNames.filter((nm) => nm !== t.name);
                          setDraft({ ...draft, enabledToolNames: nextNames });
                        }}
                        className="h-3.5 w-3.5 rounded accent-accent"
                      />
                      <span className="truncate font-mono text-[11.5px] font-medium text-fg">
                        {t.name}
                      </span>
                      {t.description && (
                        <span className="hidden truncate text-[11px] text-fg-faint sm:inline">
                          {t.description}
                        </span>
                      )}
                    </label>
                    <button
                      type="button"
                      title="点击切换该工具的读取/写入分类"
                      onClick={() => {
                        const nextKind: McpToolAccessKind =
                          t.access_kind === 'read' ? 'write' : 'read';
                        const nextTools = draft.tools.map((x) =>
                          x.name === t.name
                            ? { ...x, access_kind: nextKind, user_overridden: true }
                            : x,
                        );
                        const nextEnabled =
                          draft.permissionMode === 'read_only' && nextKind === 'write'
                            ? draft.enabledToolNames.filter((nm) => nm !== t.name)
                            : draft.enabledToolNames;
                        setDraft({
                          ...draft,
                          tools: nextTools,
                          enabledToolNames: nextEnabled,
                        });
                      }}
                      className={`shrink-0 rounded-[5px] border px-1.5 py-0.5 text-[10.5px] font-medium transition-colors cursor-pointer ${
                        t.access_kind === 'read'
                          ? 'border-ok/30 bg-ok/10 text-ok hover:bg-ok/18'
                          : 'border-warn/35 bg-warn/12 text-warn hover:bg-warn/20'
                      }`}
                    >
                      {t.access_kind === 'read' ? '读取' : '写入'}
                    </button>
                  </div>
                );
              })}
            </div>
          </div>
        )}

        {formError && (
          <div className="flex items-center gap-1.5 text-[12px] text-danger">
            <AlertCircle className="h-3.5 w-3.5 shrink-0" />
            <span>{formError}</span>
          </div>
        )}

        <div className="flex flex-wrap items-center justify-between gap-3 border-t border-line pt-3.5">
          <div className="inline-flex items-center gap-2 text-[12px] text-fg-muted">
            <Switch
              checked={draft.isEnabled}
              ariaLabel="保存后立即启用"
              onChange={(checked) => setDraft({ ...draft, isEnabled: checked })}
            />
            <span
              onClick={() => setDraft({ ...draft, isEnabled: !draft.isEnabled })}
              className="select-none cursor-pointer"
            >
              保存后立即启用
            </span>
          </div>

          <div className="flex items-center gap-2">
            <Button
              variant="secondary"
              loading={probing}
              disabled={saving}
              onClick={() => void handleProbeDraft()}
            >
              测试并获取工具
            </Button>
            <Button
              variant="primary"
              loading={saving}
              disabled={probing}
              onClick={() => void handleSaveDraft()}
            >
              保存连接器
            </Button>
          </div>
        </div>
      </div>
    );
  }

  return (
    <div className="space-y-4">
      <div className={PANEL_CLS}>
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="flex items-center gap-2">
            <h3 className="text-[14px] font-semibold text-fg">外部连接器 (MCP)</h3>
            <HelpTip label="仅支持 HTTPS 远端服务（Streamable HTTP / SSE）；凭证经加密存储且严格绑定您个人账号，团队共享画布不会共享您的连接器。开关与聊天输入框 + 菜单实时同步。" />
            <Badge tone={enabledCount > 0 ? 'accent' : 'neutral'}>
              已启用 {enabledCount}/{limits.max_enabled}
            </Badge>
          </div>

          <Button
            variant="primary"
            size="sm"
            disabled={connectors.length >= limits.max_connectors}
            onClick={() => openCreateFromPreset(presets[presets.length - 1] ?? DEFAULT_PRESETS[6])}
          >
            <Plus className="mr-1 h-3.5 w-3.5" />
            添加连接器
          </Button>
        </div>

        {/* Quick Preset Capsules */}
        <div className="mt-3.5 flex flex-wrap items-center gap-1.5">
          {presets.map((preset) => (
            <button
              key={preset.key}
              type="button"
              disabled={connectors.length >= limits.max_connectors}
              onClick={() => openCreateFromPreset(preset)}
              className="inline-flex h-7 items-center gap-1 rounded-full border border-line bg-control/65 px-2.5 text-[11.5px] font-medium text-fg-muted transition-colors hover:border-line-strong hover:bg-panel hover:text-fg disabled:opacity-45 cursor-pointer disabled:cursor-not-allowed"
            >
              <Plus className="h-3 w-3 opacity-70" />
              <span>{preset.name}</span>
            </button>
          ))}
        </div>

        {loadError && connectors.length > 0 && (
          <div className="mt-3 flex items-center justify-between gap-2 rounded-[9px] border border-danger/30 bg-danger/10 px-3 py-2 text-[12px] text-danger">
            <div className="flex min-w-0 items-center gap-1.5">
              <AlertCircle className="h-3.5 w-3.5 shrink-0" />
              <span className="truncate">{loadError}</span>
            </div>
            <Button
              variant="secondary"
              size="sm"
              loading={loading}
              onClick={() => void ensureLoaded(true)}
            >
              重试
            </Button>
          </div>
        )}

        {actionError && (
          <div className="mt-3 flex items-center gap-1.5 rounded-[9px] border border-danger/30 bg-danger/10 px-3 py-2 text-[12px] text-danger">
            <AlertCircle className="h-3.5 w-3.5 shrink-0" />
            <span>{actionError}</span>
          </div>
        )}

        <div className="mt-4">
          {loading && connectors.length === 0 ? (
            <div className="flex items-center justify-center py-12 text-fg-faint">
              <Loader2 className="h-5 w-5 animate-spin" />
            </div>
          ) : loadError && connectors.length === 0 ? (
            <div className="flex flex-col items-center justify-center rounded-[12px] border border-danger/25 bg-danger/6 px-6 py-10 text-center">
              <AlertCircle className="mb-2.5 h-6 w-6 text-danger" strokeWidth={1.75} />
              <div className="text-[13.5px] font-medium text-fg">加载外部连接器失败</div>
              <div className="mt-1 max-w-sm text-[12px] text-fg-muted">{loadError}</div>
              <div className="mt-3.5">
                <Button
                  variant="secondary"
                  size="sm"
                  loading={loading}
                  onClick={() => void ensureLoaded(true)}
                >
                  <RefreshCw className="mr-1.5 h-3.5 w-3.5" />
                  重试
                </Button>
              </div>
            </div>
          ) : connectors.length === 0 ? (
            <EmptyState
              icon={<Plug className="h-5 w-5" />}
              title="暂未添加外部连接器"
              description="点击上方预置胶囊或右上角按钮接入飞书、Notion、Figma、Firecrawl 等远端 MCP 服务"
            />
          ) : (
            <div className="space-y-2.5">
              {connectors.map((item) => {
                const permMeta = formatPermissionBadge(item.permission_mode);
                const isExpanded = expandedId === item.id;
                const isSyncing = syncingId === item.id;
                const isToggling = Boolean(togglingIds[item.id]);
                const isUpdatingTool = Boolean(updatingToolIds[item.id]);
                return (
                  <div
                    key={item.id}
                    className="rounded-[12px] border border-line bg-control/25 p-3 transition-colors hover:border-line-strong/80"
                  >
                    <div className="flex flex-wrap items-center justify-between gap-2.5">
                      <div className="flex min-w-0 flex-1 items-center gap-2">
                        <span
                          className={`flex h-7 w-7 shrink-0 items-center justify-center rounded-[8px] ${
                            item.is_enabled
                              ? 'bg-accent/14 text-accent'
                              : 'bg-control text-fg-faint'
                          }`}
                        >
                          <Plug className="h-3.5 w-3.5" strokeWidth={1.8} />
                        </span>
                        <div className="min-w-0 flex-1">
                          <div className="flex flex-wrap items-center gap-1.5">
                            <span className="truncate text-[13px] font-semibold text-fg">
                              {item.name}
                            </span>
                            <span className="rounded-[5px] border border-line bg-panel px-1.5 py-0.5 font-mono text-[10.5px] text-fg-muted">
                              {item.slug}
                            </span>
                            <Badge tone={permMeta.tone}>{permMeta.label}</Badge>
                            <span className="text-[11px] text-fg-faint tabular-nums">
                              {item.enabled_tool_count}/{item.tool_count} 工具
                            </span>
                            {item.credential_corrupted && (
                              <Badge tone="danger">密钥需重填</Badge>
                            )}
                          </div>
                          {item.last_error && (
                            <div className="mt-0.5 flex items-center gap-1 text-[11px] text-danger">
                              <ShieldAlert className="h-3 w-3 shrink-0" />
                              <span className="truncate">{item.last_error}</span>
                            </div>
                          )}
                        </div>
                      </div>

                      <div className="flex shrink-0 items-center gap-1">
                        <button
                          type="button"
                          onClick={() => setExpandedId(isExpanded ? null : item.id)}
                          title="查看与勾选工具"
                          className="inline-flex h-7 items-center gap-1 rounded-[7px] px-2 text-[11.5px] font-medium text-fg-muted transition-colors hover:bg-control hover:text-fg cursor-pointer"
                        >
                          <Wrench className="h-3.5 w-3.5" />
                          <span className="hidden sm:inline">工具</span>
                          {isExpanded ? (
                            <ChevronDown className="h-3 w-3" />
                          ) : (
                            <ChevronRight className="h-3 w-3" />
                          )}
                        </button>

                        <IconButton
                          size="sm"
                          title="重新同步远端工具"
                          aria-label="同步远端工具"
                          disabled={isSyncing}
                          onClick={() => void handleSyncTools(item)}
                        >
                          <RefreshCw
                            className={`h-3.5 w-3.5 ${isSyncing ? 'animate-spin' : ''}`}
                          />
                        </IconButton>

                        <IconButton
                          size="sm"
                          title="编辑配置"
                          aria-label="编辑连接器"
                          onClick={() => openEditConnector(item)}
                        >
                          <Pencil className="h-3.5 w-3.5" />
                        </IconButton>

                        {confirmDeleteId === item.id ? (
                          <div className="inline-flex items-center gap-1">
                            <button
                              type="button"
                              disabled={deletingId === item.id}
                              onClick={() => void handleDelete(item.id)}
                              className="h-6 rounded-[6px] bg-danger px-2 text-[11px] font-medium text-white hover:opacity-90 cursor-pointer"
                            >
                              {deletingId === item.id ? '...' : '确认'}
                            </button>
                            <button
                              type="button"
                              onClick={() => setConfirmDeleteId(null)}
                              className="h-6 rounded-[6px] border border-line bg-panel px-1.5 text-[11px] text-fg-muted hover:text-fg cursor-pointer"
                            >
                              取消
                            </button>
                          </div>
                        ) : (
                          <IconButton
                            size="sm"
                            title="删除连接器"
                            aria-label="删除连接器"
                            onClick={() => setConfirmDeleteId(item.id)}
                          >
                            <Trash2 className="h-3.5 w-3.5" />
                          </IconButton>
                        )}

                        <div className="ml-1 pl-1">
                          <Switch
                            checked={item.is_enabled}
                            disabled={isToggling}
                            ariaLabel={`启用连接器 ${item.name}`}
                            onChange={(next) => void handleToggleItemEnabled(item, next)}
                          />
                        </div>
                      </div>
                    </div>

                    {isExpanded && (
                      <div className="mt-2.5 border-t border-line/80 pt-2.5">
                        {item.tools.length === 0 ? (
                          <div className="py-2 text-center text-[11.5px] text-fg-faint">
                            暂未同步到工具，请点击右上角刷新图标测试同步
                          </div>
                        ) : (
                          <div className="max-h-48 space-y-1 overflow-y-auto pr-0.5">
                            {item.tools.map((tool, tIdx) => {
                              const blockedByReadOnly =
                                item.permission_mode === 'read_only' &&
                                tool.access_kind !== 'read';
                              const checked =
                                !blockedByReadOnly &&
                                item.enabled_tool_names.includes(tool.name);
                              const toolBusy = isUpdatingTool || isSyncing;
                              const checkboxId = `mcp-saved-tool-${item.id}-${tIdx}`;
                              return (
                                <div
                                  key={tool.name}
                                  className="flex items-center justify-between gap-2 rounded-[7px] bg-panel/80 px-2.5 py-1.5 text-[11.5px]"
                                >
                                  <label
                                    htmlFor={checkboxId}
                                    className={`flex min-w-0 flex-1 items-center gap-2 ${
                                      blockedByReadOnly || toolBusy
                                        ? 'opacity-50 cursor-not-allowed'
                                        : 'cursor-pointer'
                                    }`}
                                  >
                                    <input
                                      id={checkboxId}
                                      type="checkbox"
                                      checked={checked}
                                      disabled={blockedByReadOnly || toolBusy}
                                      onChange={(e) =>
                                        void handleToggleSavedTool(
                                          item.id,
                                          tool.name,
                                          e.target.checked,
                                        )
                                      }
                                      className="h-3.5 w-3.5 rounded accent-accent"
                                    />
                                    <span className="shrink-0 font-mono font-medium text-fg">
                                      {tool.name}
                                    </span>
                                    {tool.description && (
                                      <span className="truncate text-[11px] text-fg-faint">
                                        {tool.description}
                                      </span>
                                    )}
                                  </label>

                                  <button
                                    type="button"
                                    disabled={toolBusy}
                                    title="点击切换读取/写入分类"
                                    onClick={() =>
                                      void handleFlipSavedToolAccess(item.id, tool.name)
                                    }
                                    className={`shrink-0 rounded-[5px] border px-1.5 py-0.5 text-[10px] font-medium transition-colors disabled:opacity-50 cursor-pointer disabled:cursor-not-allowed ${
                                      tool.access_kind === 'read'
                                        ? 'border-ok/30 bg-ok/10 text-ok hover:bg-ok/18'
                                        : 'border-warn/35 bg-warn/12 text-warn hover:bg-warn/20'
                                    }`}
                                  >
                                    {tool.access_kind === 'read' ? '读取' : '写入'}
                                  </button>
                                </div>
                              );
                            })}
                          </div>
                        )}
                      </div>
                    )}
                  </div>
                );
              })}
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
