import { useEffect } from 'react';
import { AlertCircle, Loader2, Plug, RefreshCw, Settings2 } from 'lucide-react';
import { Switch } from '@/components/ui';
import { useI18n } from '@/lib/i18n';
import { useMcpConnectorsStore } from '@/store/useMcpConnectorsStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';

/**
 * Shared MCP Connector quick-toggle section embedded inside Composer `+` menus
 * (Mode A: directly toggles the user's global personal `is_enabled` switch in real time).
 */
export function McpPlusMenuSection({
  onCloseMenu,
}: {
  onCloseMenu: () => void;
}) {
  const { locale } = useI18n();
  const connectors = useMcpConnectorsStore((s) => s.connectors);
  const loading = useMcpConnectorsStore((s) => s.loading);
  const error = useMcpConnectorsStore((s) => s.error);
  const togglingIds = useMcpConnectorsStore((s) => s.togglingIds);
  const ensureLoaded = useMcpConnectorsStore((s) => s.ensureLoaded);
  const toggleEnabled = useMcpConnectorsStore((s) => s.toggleEnabled);
  const openSettingsModal = useRuntimeStore((s) => s.openSettingsModal);

  useEffect(() => {
    void ensureLoaded();
  }, [ensureLoaded]);

  const labels =
    locale === 'en'
      ? {
          section: 'Connectors (MCP)',
          configure: 'Configure',
          manage: 'Manage',
          manageTitle: 'Manage MCP connectors',
          loading: 'Loading connectors…',
          loadFailed: 'Failed to load connectors',
          retry: 'Retry',
          toggleFailed: 'Failed to toggle connector',
          switchAria: (name: string) => `Enable connector ${name}`,
        }
      : locale === 'zh-TW'
        ? {
            section: '外部連接器 (MCP)',
            configure: '設定',
            manage: '管理',
            manageTitle: '管理連接器',
            loading: '載入連接器中…',
            loadFailed: '載入連接器失敗',
            retry: '重試',
            toggleFailed: '切換連接器失敗',
            switchAria: (name: string) => `啟用連接器 ${name}`,
          }
        : {
            section: '外部连接器 (MCP)',
            configure: '配置',
            manage: '管理',
            manageTitle: '管理连接器',
            loading: '加载连接器中…',
            loadFailed: '加载连接器失败',
            retry: '重试',
            toggleFailed: '切换连接器失败',
            switchAria: (name: string) => `启用连接器 ${name}`,
          };

  const handleOpenConnectorsSettings = () => {
    onCloseMenu();
    openSettingsModal(true, 'connectors');
  };

  if (loading && connectors.length === 0) {
    return (
      <div className="pt-0.5">
        <div className="flex items-center justify-between px-2.5 py-1">
          <span className="inline-flex items-center gap-1.5 text-[11px] font-medium text-fg-faint">
            <Plug className="h-3 w-3" strokeWidth={1.8} />
            <span>{labels.section}</span>
          </span>
          <button
            type="button"
            onClick={handleOpenConnectorsSettings}
            title={labels.manageTitle}
            className="inline-flex items-center gap-0.5 rounded-[5px] px-1 py-0.5 text-[11px] text-fg-muted transition-colors hover:bg-control hover:text-fg cursor-pointer"
          >
            <Settings2 className="h-3 w-3" />
            <span>{labels.manage}</span>
          </button>
        </div>
        <div className="flex items-center gap-2 px-2.5 py-2 text-[11.5px] text-fg-faint">
          <Loader2 className="h-3.5 w-3.5 shrink-0 animate-spin" />
          <span className="truncate">{labels.loading}</span>
        </div>
      </div>
    );
  }

  if (error && connectors.length === 0) {
    return (
      <div className="pt-0.5" onClick={(e) => e.stopPropagation()}>
        <div className="flex items-center justify-between px-2.5 py-1">
          <span className="inline-flex items-center gap-1.5 text-[11px] font-medium text-fg-faint">
            <Plug className="h-3 w-3" strokeWidth={1.8} />
            <span>{labels.section}</span>
          </span>
          <button
            type="button"
            onClick={handleOpenConnectorsSettings}
            title={labels.manageTitle}
            className="inline-flex items-center gap-0.5 rounded-[5px] px-1 py-0.5 text-[11px] text-fg-muted transition-colors hover:bg-control hover:text-fg cursor-pointer"
          >
            <Settings2 className="h-3 w-3" />
            <span>{labels.manage}</span>
          </button>
        </div>
        <div className="flex items-center justify-between gap-2 rounded-[8px] px-2.5 py-1.5 text-[11.5px]">
          <span className="inline-flex min-w-0 items-center gap-1.5 text-danger">
            <AlertCircle className="h-3.5 w-3.5 shrink-0" />
            <span className="truncate" title={error}>
              {labels.loadFailed}
            </span>
          </span>
          <button
            type="button"
            onClick={(e) => {
              e.stopPropagation();
              void ensureLoaded(true);
            }}
            className="inline-flex shrink-0 items-center gap-1 rounded-[5px] border border-line bg-control px-1.5 py-0.5 text-[11px] font-medium text-fg-muted transition-colors hover:border-line-strong hover:text-fg cursor-pointer"
          >
            <RefreshCw className="h-2.5 w-2.5" />
            <span>{labels.retry}</span>
          </button>
        </div>
      </div>
    );
  }

  if (connectors.length === 0) {
    return (
      <button
        type="button"
        onClick={handleOpenConnectorsSettings}
        className="flex w-full items-center justify-between gap-2 rounded-[8px] px-2.5 py-2 text-left font-medium transition-colors hover:bg-control cursor-pointer"
      >
        <span className="inline-flex items-center gap-2.5">
          <Plug className="h-4 w-4 shrink-0 text-fg-muted" strokeWidth={1.75} />
          <span>{labels.section}</span>
        </span>
        <span className="text-[11px] font-normal text-fg-faint">{labels.configure}</span>
      </button>
    );
  }

  return (
    <div className="pt-0.5">
      <div className="flex items-center justify-between px-2.5 py-1">
        <span className="inline-flex items-center gap-1.5 text-[11px] font-medium text-fg-faint">
          <Plug className="h-3 w-3" strokeWidth={1.8} />
          <span>{labels.section}</span>
        </span>
        <button
          type="button"
          onClick={handleOpenConnectorsSettings}
          title={labels.manageTitle}
          className="inline-flex items-center gap-0.5 rounded-[5px] px-1 py-0.5 text-[11px] text-fg-muted transition-colors hover:bg-control hover:text-fg cursor-pointer"
        >
          <Settings2 className="h-3 w-3" />
          <span>{labels.manage}</span>
        </button>
      </div>

      <div className="max-h-36 space-y-0.5 overflow-y-auto">
        {connectors.map((conn) => {
          const busy = Boolean(togglingIds[conn.id]);
          return (
            <div
              key={conn.id}
              onClick={(e) => e.stopPropagation()}
              className="flex items-center justify-between gap-2 rounded-[8px] px-2.5 py-1.5 transition-colors hover:bg-control/75"
            >
              <div className="min-w-0 flex-1">
                <div className="truncate text-[12px] font-medium text-fg">{conn.name}</div>
              </div>
              <Switch
                checked={conn.is_enabled}
                disabled={busy}
                ariaLabel={labels.switchAria(conn.name)}
                onChange={(next) => {
                  void toggleEnabled(conn.id, next).catch((err) => {
                    useRuntimeStore
                      .getState()
                      .showToast(
                        err instanceof Error ? err.message : labels.toggleFailed,
                        'warning',
                      );
                  });
                }}
              />
            </div>
          );
        })}
      </div>
    </div>
  );
}
