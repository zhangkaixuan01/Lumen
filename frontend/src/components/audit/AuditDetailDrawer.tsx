import { labelFor } from '@/lib/auditLabels';
import { chargeText } from './auditFormat';
import { type ReactNode, Suspense, lazy, useEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import {
  AlertCircle,
  ArrowUpRight,
  ChevronDown,
  ChevronRight,
  Clock,
  Copy,
  ExternalLink,
  Film,
  FlaskConical,
  FolderOpen,
  GitBranch,
  Globe,
  Hash,
  ImageOff,
  Layers,
  Link2,
  Loader2,
  Maximize2,
  Music,
  Play,
  RefreshCw,
  X,
} from 'lucide-react';
import { type MediaLightboxItem } from '@/components/common/MediaLightboxModal';
import { Badge, Button, IconButton, Skeleton } from '@/components/ui';
import { useEscapeLayer } from '@/hooks/useEscapeLayer';
import { modalDialogProps } from '@/hooks/useDialogFocus';
import { usePresence } from '@/hooks/usePresence';
import {
  type AuditLogDetail,
  type AuditScope,
  fetchAuditLogDetailApi,
} from '@/lib/api';
import { LAYERS } from '@/lib/layers';
import { useAuthStore } from '@/store/useAuthStore';
import { useNavigationStore } from '@/store/useNavigationStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';

const AuditToEvalCaseModal = lazy(() => import('@/components/evals/AuditToEvalCaseModal'));
const MediaLightboxModal = lazy(() => import('@/components/common/MediaLightboxModal'));
import {
  type ExtractedMediaRef,
  buildPricingBreakdownRows,
  extractFullPromptText,
  extractMediaRefs,
  formatAuditTimeFull,
  formatLatency,
  getCategoryMeta,
  getCostBasisMeta,
  getLogActorName,
  getLogCanvasTitle,
  getLogFolderName,
  getLogNodeTitle,
  getProviderLabel,
  getStatusMeta,
} from './auditFormat';

interface AuditDetailDrawerProps {
  auditId: string | null;
  scope: AuditScope;
  teamId?: string | null;
  onClose: () => void;
  onInspectRun: (runId: string) => void;
  onSelectAuditId: (nextAuditId: string) => void;
  onOpenCanvas: (canvasId: string) => Promise<void> | void;
}

function CopyableMetaRow({
  label,
  value,
  mono = false,
  onCopy,
}: {
  label: string;
  value: string;
  mono?: boolean;
  onCopy: (text: string, label: string) => void;
}) {
  return (
    <div className="flex items-start justify-between gap-3 py-1.5 text-[12px]">
      <span className="shrink-0 text-fg-faint">{label}</span>
      <div className="flex min-w-0 items-center justify-end gap-1.5">
        <span
          title={value}
          className={`truncate text-right text-fg ${mono ? 'font-mono text-[11.5px]' : ''}`}
        >
          {value}
        </span>
        <button
          type="button"
          title={`${labelFor('复制')} ${label}`}
          aria-label={`${labelFor('复制')} ${label}`}
          onClick={() => onCopy(value, label)}
          className="inline-flex h-5 w-5 shrink-0 items-center justify-center rounded-[5px] text-fg-faint transition-colors hover:bg-hover hover:text-fg cursor-pointer"
        >
          <Copy className="h-3 w-3" />
        </button>
      </div>
    </div>
  );
}

function PlainMetaRow({ label, value }: { label: string; value: ReactNode }) {
  return (
    <div className="flex items-start justify-between gap-3 py-1.5 text-[12px]">
      <span className="shrink-0 text-fg-faint">{label}</span>
      <span className="min-w-0 break-words text-right text-fg tabular-nums">{value}</span>
    </div>
  );
}

function AuditMediaThumb({
  url,
  label,
  heightClass,
  badgeText,
  onPreview,
}: {
  url: string;
  label: string;
  heightClass: string;
  badgeText: string;
  onPreview: () => void;
}) {
  const [imgFailed, setImgFailed] = useState(false);

  useEffect(() => {
    setImgFailed(false);
  }, [url]);

  return (
    <button
      type="button"
      onClick={onPreview}
      title={labelFor("点击放大查看")}
      aria-label={`${labelFor('放大查看')} ${label || labelFor("图片")}`}
      className={`group relative flex w-full ${heightClass} items-center justify-center overflow-hidden rounded-[10px] border border-line bg-control text-left cursor-pointer transition-colors hover:border-line-strong`}
    >
      {imgFailed ? (
        <div className="flex flex-col items-center justify-center gap-1 px-2 text-center text-[11px] text-fg-faint">
          <ImageOff className="h-4 w-4 opacity-70" />
          <span className="max-w-full truncate">{label || labelFor("预览加载失败")}</span>
        </div>
      ) : (
        <img
          src={url}
          alt={label}
          loading="lazy"
          onError={() => setImgFailed(true)}
          className="h-full w-full object-cover transition-transform duration-200 group-hover:scale-[1.03]"
        />
      )}
      <span className="absolute right-1.5 bottom-1.5 inline-flex items-center gap-1 rounded-[5px] bg-black/55 px-1.5 py-0.5 text-[10px] text-white backdrop-blur-xs">
        {badgeText}
        <Maximize2 className="h-2.5 w-2.5" />
      </span>
    </button>
  );
}

export function AuditDetailDrawer({
  auditId,
  scope,
  teamId,
  onClose,
  onInspectRun,
  onSelectAuditId,
  onOpenCanvas,
}: AuditDetailDrawerProps) {
  const isOpen = Boolean(auditId);
  const presence = usePresence(isOpen, 220);
  const showToast = useRuntimeStore((s) => s.showToast);
  const isAdmin = Boolean(useAuthStore((s) => s.user?.is_admin));
  const enterAdminEvals = useNavigationStore((s) => s.enterAdminEvals);

  const [detail, setDetail] = useState<AuditLogDetail | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');
  const [reloadTick, setReloadTick] = useState(0);
  const [vendorUsageOpen, setVendorUsageOpen] = useState(false);
  const [openingCanvas, setOpeningCanvas] = useState(false);
  const [evalCaseModalOpen, setEvalCaseModalOpen] = useState(false);
  const [lightboxState, setLightboxState] = useState<{
    items: MediaLightboxItem[];
    index: number;
  } | null>(null);
  const reqSeqRef = useRef(0);
  const backdropPointerDownRef = useRef(false);

  useEscapeLayer(
    isOpen,
    () => {
      onClose();
      return true;
    },
    LAYERS.MODAL,
  );

  // Clear cached detail only after the slide-out animation unmounts the drawer
  useEffect(() => {
    if (!presence.mounted && !isOpen) {
      setDetail(null);
      setError('');
      setLoading(false);
      setVendorUsageOpen(false);
      setEvalCaseModalOpen(false);
      setLightboxState(null);
    }
  }, [presence.mounted, isOpen]);

  useEffect(() => {
    setLightboxState(null);
  }, [isOpen, auditId]);

  useEffect(() => {
    if (!auditId) return;
    const seq = ++reqSeqRef.current;
    const controller = new AbortController();
    setDetail(null);
    setLoading(true);
    setError('');
    setVendorUsageOpen(false);
    setLightboxState(null);
    fetchAuditLogDetailApi(auditId, scope, scope === 'team' ? teamId : null, {
      signal: controller.signal,
    })
      .then((res) => {
        if (controller.signal.aborted || seq !== reqSeqRef.current) return;
        setDetail(res);
      })
      .catch((err) => {
        if (controller.signal.aborted || seq !== reqSeqRef.current) return;
        setDetail(null);
        setError(err instanceof Error ? err.message : labelFor("加载调用详情失败"));
      })
      .finally(() => {
        if (!controller.signal.aborted && seq === reqSeqRef.current) {
          setLoading(false);
        }
      });
    return () => {
      controller.abort();
    };
  }, [auditId, scope, teamId, reloadTick]);

  const handleCopy = async (text: string, label: string) => {
    try {
      await navigator.clipboard.writeText(text);
      showToast(`${labelFor('已复制')} ${label}`, 'success');
    } catch {
      showToast(labelFor("复制失败，请手动选中复制"), 'warning');
    }
  };

  const openMediaPreview = (
    refs: ExtractedMediaRef[],
    targetUrl: string,
    sectionPrefix: string,
  ) => {
    if (loading || (auditId && detail?.id && detail.id !== auditId)) return;
    const previewable = refs.filter(
      (r): r is ExtractedMediaRef & { kind: 'image' | 'video' | 'audio' } =>
        r.kind === 'image' || r.kind === 'video' || r.kind === 'audio',
    );
    if (previewable.length === 0) return;
    const items: MediaLightboxItem[] = previewable.map((r, i) => ({
      id: `${detail?.id ?? 'audit'}-${sectionPrefix}-${i}`,
      url: r.url,
      modality: r.kind,
      title:
        r.label && r.label !== 'url' && r.label !== 'media'
          ? r.label
          : sectionPrefix === 'output'
            ? `${labelFor('产出媒体')} ${i + 1}`
            : `${labelFor('参考素材')} ${i + 1}`,
      metaText: detail?.model_id || undefined,
    }));
    const targetIdx = previewable.findIndex((r) => r.url === targetUrl);
    setLightboxState({
      items,
      index: targetIdx >= 0 ? targetIdx : 0,
    });
  };

  if (!presence.mounted || typeof document === 'undefined') return null;

  const catMeta = detail ? getCategoryMeta(detail.category) : null;
  const statusMeta = detail ? getStatusMeta(detail.status) : null;
  const basisMeta = detail ? getCostBasisMeta(detail.cost_basis, detail.status, detail.error_code, detail.pricing_detail?.note) : null;
  const promptText = detail ? extractFullPromptText(detail) : '';
  const inputMediaRefs = detail ? extractMediaRefs(detail.input_payload, 10) : [];
  const outputMediaRefs = detail ? extractMediaRefs(detail.output_payload, 10) : [];
  const pricingRows = detail ? buildPricingBreakdownRows(detail) : [];
  const hasParams = Boolean(detail?.params && Object.keys(detail.params).length > 0);
  const hasVendorUsage = Boolean(
    detail?.vendor_usage && Object.keys(detail.vendor_usage).length > 0,
  );
  const relatedLogs = detail?.related_logs ?? [];
  const showClientIp = Boolean(detail?.can_view_client_ip && detail?.client_ip);
  const folderName = detail ? getLogFolderName(detail) : null;
  const canvasTitle = detail ? getLogCanvasTitle(detail) : null;
  const nodeTitle = detail ? getLogNodeTitle(detail) : null;
  const actorName = detail ? getLogActorName(detail) : '—';
  const isAgentTurnRecord = Boolean(
    detail &&
      (detail.action === 'agent_turn' || (detail.category === 'agent_chat' && !detail.action)),
  );
  const agentTurnSibling = !isAgentTurnRecord && detail?.run_id
    ? relatedLogs.find(
        (sib) =>
          sib.id !== detail.id &&
          (sib.action === 'agent_turn' || (sib.category === 'agent_chat' && !sib.action)),
      ) ?? null
    : null;

  return createPortal(
    <>
      <div
        {...modalDialogProps(isOpen)}
        aria-label={labelFor("调用审计详情")}
        style={{ zIndex: LAYERS.MODAL }}
        onPointerDown={(e) => {
          backdropPointerDownRef.current = e.target === e.currentTarget;
        }}
        onPointerUp={(e) => {
          if (e.target !== e.currentTarget) backdropPointerDownRef.current = false;
        }}
        onClick={(e) => {
          const shouldClose =
            e.target === e.currentTarget && backdropPointerDownRef.current;
          backdropPointerDownRef.current = false;
          if (shouldClose) onClose();
        }}
        className={`fixed inset-0 flex justify-end transition-opacity duration-200 ${
          presence.active ? 'bg-scrim opacity-100 backdrop-blur-[3px]' : 'pointer-events-none opacity-0'
        }`}
      >
      <aside
        onClick={(e) => e.stopPropagation()}
        className={`flex h-full w-full max-w-[520px] flex-col border-l border-line-strong/80 bg-elevated/98 text-fg shadow-lm-lg backdrop-blur-2xl transition-transform duration-220 ease-[cubic-bezier(0.2,0.8,0.2,1)] ${
          presence.active ? 'translate-x-0' : 'translate-x-full'
        }`}
      >
        {/* Header */}
        <header className="shrink-0 border-b border-line px-5 py-4">
          <div className="flex items-start justify-between gap-3">
            <div className="min-w-0 flex-1">
              {loading && !detail ? (
                <div className="space-y-2">
                  <Skeleton className="h-5 w-44" />
                  <Skeleton className="h-4 w-64" />
                </div>
              ) : detail && catMeta && statusMeta ? (
                <>
                  <div className="flex flex-wrap items-center gap-1.5">
                    <span
                      className="inline-flex items-center gap-1.5 rounded-full border border-line px-2 py-0.5 text-[11px] font-medium text-fg"
                      style={{
                        backgroundColor: `color-mix(in srgb, ${catMeta.colorVar} 14%, transparent)`,
                        borderColor: `color-mix(in srgb, ${catMeta.colorVar} 30%, transparent)`,
                      }}
                    >
                      <span
                        className="h-1.5 w-1.5 rounded-full"
                        style={{ backgroundColor: catMeta.colorVar }}
                      />
                      {catMeta.label}
                    </span>
                    <Badge tone={statusMeta.tone}>{statusMeta.label}</Badge>
                    <Badge tone="neutral">{getProviderLabel(detail.provider)}</Badge>
                    {detail.action && (
                      <span className="rounded-[6px] bg-control px-1.5 py-0.5 font-mono text-[10.5px] text-fg-faint">
                        {detail.action}
                      </span>
                    )}
                    {isAdmin && detail.agent_spec_version_tag && (
                      <button
                        type="button"
                        title={labelFor("在 Agent 评测中心查看该 Spec 版本详情")}
                        onClick={() => {
                          onClose();
                          enterAdminEvals(
                            detail.agent_spec_version_id
                              ? `tab=versions&version=${encodeURIComponent(detail.agent_spec_version_id)}`
                              : 'tab=versions',
                          );
                        }}
                        className="inline-flex items-center gap-1 rounded-full border border-accent/30 bg-accent-soft/75 px-2 py-0.5 font-mono text-[10.5px] font-medium text-accent transition-colors hover:bg-accent/15 cursor-pointer"
                      >
                        <GitBranch className="h-2.5 w-2.5" />
                        <span>{detail.agent_spec_version_tag}</span>
                      </button>
                    )}
                  </div>
                  <div
                    title={detail.model_id}
                    className="mt-2 truncate font-mono text-[14px] font-semibold text-fg"
                  >
                    {detail.model_id}
                  </div>
                </>
              ) : (
                <div className="text-[14px] font-semibold text-fg">{labelFor("调用审计详情")}</div>
              )}
            </div>

            <IconButton
              size="sm"
              onClick={onClose}
              title={labelFor("关闭 (Esc)")}
              aria-label={labelFor("关闭详情抽屉")}
              className="-mt-0.5 -mr-1 shrink-0"
            >
              <X className="h-4 w-4" />
            </IconButton>
          </div>

          {/* Cost Hero Strip */}
          {detail && basisMeta && (
            <div className="mt-3.5 flex flex-wrap items-center justify-between gap-2 rounded-[12px] border border-line bg-control/60 px-3.5 py-2.5">
              <div className="flex items-baseline gap-2">
                <span className="font-mono text-[20px] leading-none font-semibold tracking-[-0.02em] text-fg tabular-nums">
                  {chargeText(detail.cost_cny, detail.status, detail.cost_basis, true)}
                </span>
                <Badge tone={basisMeta.tone}>{basisMeta.full}</Badge>
              </div>
              <Badge tone={detail.key_source === 'byok' ? 'accent' : 'neutral'}>
                {detail.key_source === 'byok' ? labelFor("自备 Key (BYOK)") : labelFor("平台 Key")}
              </Badge>
            </div>
          )}

          {/* Admin-Only Audit-to-Eval-Case Action Strip */}
          {isAdmin && detail && (isAgentTurnRecord || agentTurnSibling) && (
            <div
              className={
                isAgentTurnRecord
                  ? 'mt-2.5 flex items-center justify-end'
                  : 'mt-2.5 flex flex-wrap items-center justify-between gap-2 rounded-[10px] border border-line bg-panel px-3 py-2'
              }
            >
              {isAgentTurnRecord ? (
                detail.existing_eval_case_id ? (
                  <Button
                    variant="secondary"
                    size="sm"
                    icon={<ArrowUpRight className="h-3.5 w-3.5 text-ok" />}
                    onClick={() => {
                      onClose();
                      enterAdminEvals(
                        detail.existing_eval_case_id
                          ? `tab=datasets&case=${encodeURIComponent(detail.existing_eval_case_id)}`
                          : 'tab=datasets',
                      );
                    }}
                  >
                    {labelFor("已转入回归集（去查看）")}
                  </Button>
                ) : (
                  <Button
                    variant="secondary"
                    size="sm"
                    icon={<FlaskConical className="h-3.5 w-3.5 text-accent" />}
                    onClick={() => setEvalCaseModalOpen(true)}
                  >
                    {labelFor("加入回归评测集")}
                  </Button>
                )
              ) : agentTurnSibling ? (
                <button
                  type="button"
                  onClick={() => onSelectAuditId(agentTurnSibling.id)}
                  className="inline-flex w-full items-center justify-between gap-2 text-left text-[11.5px] font-medium text-accent hover:underline cursor-pointer"
                >
                  <span className="inline-flex items-center gap-1.5">
                    <FlaskConical className="h-3.5 w-3.5 shrink-0" />
                    <span>{labelFor("切换到主对话记录后可转入评测集 →")}</span>
                  </span>
                  <ArrowUpRight className="h-3.5 w-3.5 shrink-0" />
                </button>
              ) : null}
            </div>
          )}
        </header>

        {/* Scrollable Content */}
        <div className="min-h-0 flex-1 space-y-4 overflow-y-auto px-5 py-4">
          {loading && !detail ? (
            <div className="space-y-3">
              <Skeleton className="h-36 w-full rounded-[14px]" />
              <Skeleton className="h-28 w-full rounded-[14px]" />
              <Skeleton className="h-32 w-full rounded-[14px]" />
            </div>
          ) : error ? (
            <div className="rounded-[14px] border border-danger/30 bg-danger/10 p-4 text-[13px] text-danger">
              <div className="flex items-start gap-2">
                <AlertCircle className="mt-0.5 h-4 w-4 shrink-0" />
                <div className="min-w-0 flex-1">
                  <div className="font-medium">{labelFor("加载审计详情失败")}</div>
                  <p className="mt-1 text-[12px] opacity-90">{error}</p>
                  <Button
                    variant="secondary"
                    size="sm"
                    icon={<RefreshCw className="h-3 w-3" />}
                    onClick={() => setReloadTick((n) => n + 1)}
                    className="mt-3"
                  >
                    {labelFor("重试")}
                  </Button>
                </div>
              </div>
            </div>
          ) : detail ? (
            <>
              {loading && (
                <div className="flex items-center gap-1.5 text-[11.5px] text-fg-faint">
                  <Loader2 className="h-3 w-3 animate-spin" />
                  <span>{labelFor("正在切换详情…")}</span>
                </div>
              )}

              {/* 1. Reconciliation & Timeline Card */}
              <section className="rounded-[14px] border border-line bg-panel p-4 shadow-lm-sm">
                <div className="mb-2 flex items-center justify-between gap-2">
                  <h4 className="flex items-center gap-1.5 text-[12.5px] font-semibold text-fg">
                    <Hash className="h-3.5 w-3.5 text-fg-faint" />
                    <span>{labelFor("对账与时间轴")}</span>
                  </h4>
                  {detail.canvas_id && (
                    <Button
                      variant="secondary"
                      size="sm"
                      loading={openingCanvas}
                      icon={<ArrowUpRight className="h-3.5 w-3.5" />}
                      onClick={() => {
                        const cid = detail.canvas_id;
                        if (!cid || openingCanvas) return;
                        setOpeningCanvas(true);
                        void Promise.resolve(onOpenCanvas(cid)).finally(() => {
                          setOpeningCanvas(false);
                        });
                      }}
                    >
                      {labelFor("打开画布")}
                    </Button>
                  )}
                </div>

                <div className="divide-y divide-line/70">
                  <CopyableMetaRow label={labelFor("审计单号")} value={detail.id} mono onCopy={handleCopy} />
                  {detail.vendor_task_id && (
                    <CopyableMetaRow
                      label={labelFor("第三方 Task ID")}
                      value={detail.vendor_task_id}
                      mono
                      onCopy={handleCopy}
                    />
                  )}
                  {detail.vendor_request_id && (
                    <CopyableMetaRow
                      label={labelFor("第三方 Request ID")}
                      value={detail.vendor_request_id}
                      mono
                      onCopy={handleCopy}
                    />
                  )}
                  {detail.parent_vendor_task_id && (
                    <CopyableMetaRow
                      label={labelFor("上游父 Task ID")}
                      value={detail.parent_vendor_task_id}
                      mono
                      onCopy={handleCopy}
                    />
                  )}
                  <PlainMetaRow label={labelFor("发起时间")} value={formatAuditTimeFull(detail.started_at)} />
                  <PlainMetaRow
                    label={labelFor("完成时间")}
                    value={detail.completed_at ? formatAuditTimeFull(detail.completed_at) : '—'}
                  />
                  <PlainMetaRow label={labelFor("总耗时")} value={formatLatency(detail.latency_ms)} />
                  {detail.first_token_ms !== null && detail.first_token_ms !== undefined && (
                    <PlainMetaRow
                      label={labelFor("首字耗时 TTFT")}
                      value={formatLatency(detail.first_token_ms)}
                    />
                  )}
                  {showClientIp && detail.client_ip && (
                    <CopyableMetaRow
                      label={labelFor("客户端 IP")}
                      value={detail.client_ip}
                      mono
                      onCopy={handleCopy}
                    />
                  )}
                  {actorName !== '—' && <PlainMetaRow label={labelFor("触发用户")} value={actorName} />}
                  {(folderName || canvasTitle || nodeTitle) && (
                    <PlainMetaRow
                      label={labelFor("项目 / 画布 / 节点")}
                      value={
                        <span className="inline-flex flex-wrap items-center justify-end gap-1 text-right">
                          {folderName && (
                            <span className="inline-flex items-center gap-1 text-fg-muted">
                              <FolderOpen className="h-3 w-3 shrink-0 text-fg-faint" />
                              {folderName}
                            </span>
                          )}
                          {folderName && canvasTitle && <span className="text-fg-faint">/</span>}
                          {canvasTitle && (
                            <span className="font-medium text-fg">{canvasTitle}</span>
                          )}
                          {nodeTitle && (
                            <>
                              <span className="text-fg-faint">·</span>
                              <span className="text-fg-muted">{nodeTitle}</span>
                            </>
                          )}
                        </span>
                      }
                    />
                  )}
                </div>
              </section>

              {/* 2. Input Details */}
              <section className="rounded-[14px] border border-line bg-panel p-4 shadow-lm-sm">
                <div className="mb-2.5 flex items-center justify-between gap-2">
                  <h4 className="text-[12.5px] font-semibold text-fg">{labelFor("输入详情")}</h4>
                  {promptText && (
                    <button
                      type="button"
                      onClick={() => void handleCopy(promptText, labelFor("输入文本"))}
                      className="inline-flex items-center gap-1 rounded-[6px] px-2 py-0.5 text-[11px] font-medium text-fg-muted hover:bg-hover hover:text-fg cursor-pointer"
                    >
                      <Copy className="h-3 w-3" />
                      <span>{labelFor("复制文本")}</span>
                    </button>
                  )}
                </div>

                {promptText ? (
                  <div className="max-h-52 overflow-y-auto rounded-[10px] border border-line bg-control/55 px-3 py-2.5 text-[12.5px] leading-relaxed whitespace-pre-wrap break-words text-fg">
                    {promptText}
                  </div>
                ) : (
                  <div className="rounded-[10px] border border-dashed border-line px-3 py-3 text-[12px] text-fg-faint">
                    {labelFor("无文本提示词摘要")}
                  </div>
                )}

                {inputMediaRefs.length > 0 && (
                  <div className="mt-3">
                    <div className="mb-1.5 text-[11px] font-medium text-fg-faint">
                      {labelFor("参考素材 (")}{inputMediaRefs.length})
                    </div>
                    <div className="grid grid-cols-2 gap-2">
                      {inputMediaRefs.map((ref, idx) =>
                        ref.kind === 'image' ? (
                          <AuditMediaThumb
                            key={`${detail.id}-${ref.url}-${idx}`}
                            url={ref.url}
                            label={ref.label}
                            heightClass="h-24"
                            badgeText={ref.label}
                            onPreview={() => openMediaPreview(inputMediaRefs, ref.url, 'input')}
                          />
                        ) : ref.kind === 'video' || ref.kind === 'audio' ? (
                          <button
                            key={`${detail.id}-${ref.url}-${idx}`}
                            type="button"
                            onClick={() => openMediaPreview(inputMediaRefs, ref.url, 'input')}
                            title={labelFor("点击放大播放预览")}
                            className="flex w-full items-center gap-2 rounded-[10px] border border-line bg-control/70 px-2.5 py-2 text-left text-[11.5px] text-fg-muted transition-colors hover:border-line-strong hover:text-fg cursor-pointer"
                          >
                            {ref.kind === 'video' ? (
                              <Film className="h-3.5 w-3.5 shrink-0 text-accent" />
                            ) : (
                              <Music className="h-3.5 w-3.5 shrink-0 text-ok" />
                            )}
                            <span className="min-w-0 flex-1 truncate">{ref.label}</span>
                            <Play className="h-3 w-3 shrink-0 opacity-70" />
                          </button>
                        ) : (
                          <a
                            key={`${detail.id}-${ref.url}-${idx}`}
                            href={ref.url}
                            target="_blank"
                            rel="noopener noreferrer"
                            className="flex items-center gap-2 rounded-[10px] border border-line bg-control/70 px-2.5 py-2 text-[11.5px] text-fg-muted transition-colors hover:border-line-strong hover:text-fg"
                          >
                            <Link2 className="h-3.5 w-3.5 shrink-0 text-fg-faint" />
                            <span className="min-w-0 flex-1 truncate">{ref.label}</span>
                            <ExternalLink className="h-3 w-3 shrink-0 opacity-70" />
                          </a>
                        ),
                      )}
                    </div>
                  </div>
                )}
              </section>

              {/* 3. Request Params JSON */}
              {hasParams && (
                <section className="rounded-[14px] border border-line bg-panel p-4 shadow-lm-sm">
                  <div className="mb-2 flex items-center justify-between gap-2">
                    <h4 className="text-[12.5px] font-semibold text-fg">{labelFor("请求参数 JSON")}</h4>
                    <button
                      type="button"
                      onClick={() =>
                        void handleCopy(JSON.stringify(detail.params, null, 2), labelFor("请求参数 JSON"))
                      }
                      className="inline-flex items-center gap-1 rounded-[6px] px-2 py-0.5 text-[11px] font-medium text-fg-muted hover:bg-hover hover:text-fg cursor-pointer"
                    >
                      <Copy className="h-3 w-3" />
                      <span>{labelFor("复制 JSON")}</span>
                    </button>
                  </div>
                  <pre className="max-h-52 overflow-auto rounded-[10px] border border-line bg-control/60 p-3 font-mono text-[11.5px] leading-relaxed text-fg-muted">
                    {JSON.stringify(detail.params, null, 2)}
                  </pre>
                </section>
              )}

              {/* 4. Billing & Usage Breakdown */}
              <section className="rounded-[14px] border border-line bg-panel p-4 shadow-lm-sm">
                <h4 className="mb-2 text-[12.5px] font-semibold text-fg">{labelFor("计费与用量拆解")}</h4>
                {pricingRows.length > 0 ? (
                  <div className="divide-y divide-line/70">
                    {pricingRows.map((row, idx) => (
                      <PlainMetaRow key={`${row.label}-${idx}`} label={row.label} value={row.value} />
                    ))}
                  </div>
                ) : (
                  <div className="py-1 text-[12px] text-fg-faint">
                    {labelFor("暂无详细计费拆解信息")}
                  </div>
                )}

                {hasVendorUsage && (
                  <div className="mt-3 border-t border-line pt-2.5">
                    <div className="flex items-center justify-between gap-2">
                      <button
                        type="button"
                        onClick={() => setVendorUsageOpen((v) => !v)}
                        className="inline-flex items-center gap-1 text-[11.5px] font-medium text-fg-muted hover:text-fg cursor-pointer"
                      >
                        {vendorUsageOpen ? (
                          <ChevronDown className="h-3.5 w-3.5" />
                        ) : (
                          <ChevronRight className="h-3.5 w-3.5" />
                        )}
                        <span>{labelFor("原始厂商 usage JSON")}</span>
                      </button>
                      {vendorUsageOpen && (
                        <button
                          type="button"
                          onClick={() =>
                            void handleCopy(
                              JSON.stringify(detail.vendor_usage, null, 2),
                              'vendor_usage',
                            )
                          }
                          className="inline-flex items-center gap-1 rounded-[6px] px-2 py-0.5 text-[11px] font-medium text-fg-muted hover:bg-hover hover:text-fg cursor-pointer"
                        >
                          <Copy className="h-3 w-3" />
                          <span>{labelFor("复制")}</span>
                        </button>
                      )}
                    </div>
                    {vendorUsageOpen && (
                      <pre className="mt-2 max-h-48 overflow-auto rounded-[10px] border border-line bg-control/60 p-3 font-mono text-[11px] leading-relaxed text-fg-muted">
                        {JSON.stringify(detail.vendor_usage, null, 2)}
                      </pre>
                    )}
                  </div>
                )}
              </section>

              {/* 5. Output / Error */}
              <section className="rounded-[14px] border border-line bg-panel p-4 shadow-lm-sm">
                <h4 className="mb-2.5 text-[12.5px] font-semibold text-fg">{labelFor("输出 / 报错")}</h4>

                {(detail.error_code || detail.error_message) && (
                  <div className="mb-3 rounded-[10px] border border-danger/30 bg-danger/10 p-3 text-[12px] text-danger">
                    <div className="flex items-center justify-between gap-2">
                      <div className="flex items-center gap-1.5 font-semibold">
                        <AlertCircle className="h-3.5 w-3.5 shrink-0" />
                        <span>{detail.error_code || labelFor("调用异常")}</span>
                      </div>
                      {detail.error_message && (
                        <button
                          type="button"
                          onClick={() =>
                            void handleCopy(
                              `${detail.error_code ? `[${detail.error_code}] ` : ''}${detail.error_message}`,
                              labelFor("错误信息"),
                            )
                          }
                          className="inline-flex items-center gap-1 rounded-[5px] px-1.5 py-0.5 text-[11px] hover:bg-danger/15 cursor-pointer"
                        >
                          <Copy className="h-3 w-3" />
                          <span>{labelFor("复制")}</span>
                        </button>
                      )}
                    </div>
                    {detail.error_message && (
                      <p className="mt-1.5 max-h-48 overflow-y-auto font-mono text-[11.5px] leading-relaxed whitespace-pre-wrap break-words opacity-95">
                        {detail.error_message}
                      </p>
                    )}
                  </div>
                )}

                {detail.output_summary ? (
                  <div className="max-h-48 overflow-y-auto rounded-[10px] border border-line bg-control/55 px-3 py-2.5 text-[12.5px] leading-relaxed whitespace-pre-wrap break-words text-fg">
                    {detail.output_summary}
                  </div>
                ) : !detail.error_code && !detail.error_message && outputMediaRefs.length === 0 ? (
                  <div className="rounded-[10px] border border-dashed border-line px-3 py-3 text-[12px] text-fg-faint">
                    {labelFor("暂无输出内容记录")}
                  </div>
                ) : null}

                {outputMediaRefs.length > 0 && (
                  <div className="mt-3">
                    <div className="mb-1.5 text-[11px] font-medium text-fg-faint">
                      {labelFor("产出媒体 (")}{outputMediaRefs.length})
                    </div>
                    <div className="grid grid-cols-2 gap-2">
                      {outputMediaRefs.map((ref, idx) =>
                        ref.kind === 'image' ? (
                          <AuditMediaThumb
                            key={`${detail.id}-${ref.url}-${idx}`}
                            url={ref.url}
                            label={ref.label}
                            heightClass="h-28"
                            badgeText={labelFor("放大查看")}
                            onPreview={() => openMediaPreview(outputMediaRefs, ref.url, 'output')}
                          />
                        ) : ref.kind === 'video' || ref.kind === 'audio' ? (
                          <button
                            key={`${detail.id}-${ref.url}-${idx}`}
                            type="button"
                            onClick={() => openMediaPreview(outputMediaRefs, ref.url, 'output')}
                            title={labelFor("点击放大播放预览")}
                            className="flex w-full items-center gap-2 rounded-[10px] border border-line bg-control/70 px-2.5 py-2 text-left text-[11.5px] text-fg-muted transition-colors hover:border-line-strong hover:text-fg cursor-pointer"
                          >
                            {ref.kind === 'video' ? (
                              <Film className="h-3.5 w-3.5 shrink-0 text-accent" />
                            ) : (
                              <Music className="h-3.5 w-3.5 shrink-0 text-ok" />
                            )}
                            <span className="min-w-0 flex-1 truncate">{ref.label}</span>
                            <Play className="h-3 w-3 shrink-0 opacity-70" />
                          </button>
                        ) : (
                          <a
                            key={`${detail.id}-${ref.url}-${idx}`}
                            href={ref.url}
                            target="_blank"
                            rel="noopener noreferrer"
                            className="flex items-center gap-2 rounded-[10px] border border-line bg-control/70 px-2.5 py-2 text-[11.5px] text-fg-muted transition-colors hover:border-line-strong hover:text-fg"
                          >
                            <Globe className="h-3.5 w-3.5 shrink-0 text-fg-faint" />
                            <span className="min-w-0 flex-1 truncate">{ref.label}</span>
                            <ExternalLink className="h-3 w-3 shrink-0 opacity-70" />
                          </a>
                        ),
                      )}
                    </div>
                  </div>
                )}
              </section>

              {/* 6. Related Invocations in Same Run */}
              {detail.run_id && (
                <section className="rounded-[14px] border border-line bg-panel p-4 shadow-lm-sm">
                  <div className="mb-2.5 flex items-center justify-between gap-2">
                    <h4 className="flex items-center gap-1.5 text-[12.5px] font-semibold text-fg">
                      <Layers className="h-3.5 w-3.5 text-fg-faint" />
                      <span>{labelFor("关联调用预览 (")}{relatedLogs.length})</span>
                    </h4>
                    {detail.run_id && (
                      <span className="font-mono text-[10.5px] text-fg-faint">
                        {detail.run_id}
                      </span>
                    )}
                  </div>
                  <button type="button" className="mb-2 text-xs text-accent"
                    onClick={() => onInspectRun(detail.run_id!)}>
                    {labelFor("查看本次创作 · 保留权限和日期，清除其他筛选")}
                  </button>
                  <div className="space-y-1.5">
                    {relatedLogs.map((sib) => {
                      const sibCat = getCategoryMeta(sib.category);
                      const sibSt = getStatusMeta(sib.status);
                      const isSelf = sib.id === detail.id;
                      return (
                        <button
                          key={sib.id}
                          type="button"
                          onClick={() => {
                            if (!isSelf) onSelectAuditId(sib.id);
                          }}
                          className={`flex w-full items-center justify-between gap-2 rounded-[10px] border px-3 py-2 text-left transition-colors ${
                            isSelf
                              ? 'border-accent/40 bg-accent-soft/60 cursor-default'
                              : 'border-line bg-control/40 hover:border-line-strong hover:bg-control cursor-pointer'
                          }`}
                        >
                          <div className="flex min-w-0 items-center gap-2">
                            <span
                              className="h-2 w-2 shrink-0 rounded-full"
                              style={{ backgroundColor: sibCat.colorVar }}
                            />
                            <div className="min-w-0">
                              <div className="flex items-center gap-1.5">
                                <span className="text-[12px] font-medium text-fg">
                                  {sibCat.shortLabel}
                                </span>
                                <span className="truncate font-mono text-[11px] text-fg-muted">
                                  {sib.model_id}
                                </span>
                              </div>
                              <div className="mt-0.5 flex items-center gap-2 text-[11px] text-fg-faint tabular-nums">
                                <span className="inline-flex items-center gap-1">
                                  <Clock className="h-2.5 w-2.5" />
                                  {formatLatency(sib.latency_ms)}
                                </span>
                                <span>{sibSt.label}</span>
                              </div>
                            </div>
                          </div>
                          <div className="shrink-0 font-mono text-[12px] font-medium text-fg tabular-nums">
                            {chargeText(sib.cost_cny, sib.status, sib.cost_basis)} · {getCostBasisMeta(sib.cost_basis, sib.status, sib.error_code).short}
                          </div>
                        </button>
                      );
                    })}
                  </div>
                </section>
              )}
            </>
          ) : null}
        </div>
      </aside>
      </div>

      {isAdmin && evalCaseModalOpen && (
        <Suspense fallback={null}>
          <AuditToEvalCaseModal
            open={evalCaseModalOpen}
            auditId={auditId ?? detail?.id ?? null}
            onClose={() => setEvalCaseModalOpen(false)}
            onSelectAuditId={onSelectAuditId}
            onCreated={(created) => {
              setDetail((prev) =>
                prev ? { ...prev, existing_eval_case_id: created.id } : prev,
              );
            }}
          />
        </Suspense>
      )}
      {lightboxState && (
        <Suspense fallback={null}>
          <MediaLightboxModal
            open={Boolean(lightboxState)}
            index={lightboxState.index}
            items={lightboxState.items}
            onIndexChange={(nextIndex) =>
              setLightboxState((prev) => (prev ? { ...prev, index: nextIndex } : null))
            }
            onClose={() => setLightboxState(null)}
          />
        </Suspense>
      )}
    </>,
    document.body,
  );
}
