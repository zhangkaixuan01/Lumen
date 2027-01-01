import { deliveryOutcome } from '@/store/timelineJobs';
import { useEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import type { TimelineRenderJob } from '@/api/timeline';
import { useEscapeLayer } from '@/hooks/useEscapeLayer';
import { LAYERS } from '@/lib/layers';
import { sanitizeFileBase } from './canvasMedia';
import { downloadStoryboardMarkdown, type StoryboardExportInput } from './storyboardExport';

// Only re-expose this user's files for this exact saved project. A completed
// job is for display/download only and must not trigger another canvas write.
export function projectDelivery(
  jobs: Record<string, TimelineRenderJob>, canvasId: string | null | undefined,
  nodeId: string | null | undefined, userId: string | undefined, kind: TimelineRenderJob['kind'],
) {
  if (!canvasId || !nodeId || !userId) return;
  const candidates = Object.values(jobs).reverse().filter(j =>
    j.canvas_id === canvasId && j.kind === kind && j.quality !== 'proxy' &&
    (j.user_id ? j.user_id === userId : !!j.client_timeline_node_id) &&
    (j.result?.node_id || j.client_timeline_node_id) === nodeId);
  const active = candidates.find(j => j.status === 'queued' || j.status === 'running');
  if (active) return active;
  return candidates.find(j => j.status === 'done' && j.result?.url);
}

function deliveryRevision(job?: TimelineRenderJob | null) {
  const result = job?.result;
  const version = result?.spec_overwritten === false ? result.base_revision : result?.revision ?? result?.base_revision;
  return version != null ? `r${version}` : job?.client_revision_label;
}

export function deliveryName(title: string, revision: string, job?: TimelineRenderJob | null) {
  const result = job?.result;
  const size = result?.width && result.height ? `${result.width}x${result.height}` : '';
  const stamp = deliveryRevision(job) ?? (job ? job.job_id.slice(-6) : revision);
  return [sanitizeFileBase(title, '成片'), stamp, size].filter(Boolean).join('_');
}

export function deliveryStatus(job?: TimelineRenderJob | null, downloading = false, downloaded?: string, failed?: string) {
  if (!job) return '待生成';
  if (job.status === 'cancelled') return '已取消，可重新提交';
  if (job.status === 'failed') return '失败，请核对后重试';
  if (job.status !== 'done') return (job.stage || (job.kind === 'bundle' ? '正在打包' : '正在渲染')) + ` ${Math.round(job.progress ?? 0)}%`;
  const result = job.result;
  if (!result?.url) return '未取得文件，请检查任务结果';
  const marker = downloading ? '下载中' : failed === job.job_id ? '下载失败，可重试' : downloaded === job.job_id ? '下载已发起' :
    '可下载';
  return [deliveryRevision(job),
    result?.width && result.height && `${result.width}×${result.height}`,
    result?.duration_sec && `${result.duration_sec.toFixed(2)}s`,
    deliveryOutcome(job), marker].filter(Boolean).join(' · ');
}

export function PrintPreview({ sheet, onClose, onDownload }: {
  onDownload: () => void;
  sheet: { html: string; input: StoryboardExportInput }; onClose: () => void;
}) {
  const frame = useRef<HTMLIFrameElement>(null);
  const [loaded, ready] = useState(false);
  const [notice, setNotice] = useState('预览已准备。请选择打印或下载文稿。');
  const close = useRef<HTMLButtonElement>(null);
  useEffect(() => {
    const active = document.activeElement;
    close.current?.focus();
    return () => { if (active instanceof HTMLElement) active.focus(); };
  }, []);
  useEscapeLayer(true, () => { onClose(); return true; }, LAYERS.MODAL + 5);
  return createPortal(<div role="dialog" aria-modal="true" aria-label="分镜单预览"
    className="fixed inset-0 flex flex-col items-center gap-3 bg-black/70 p-4"
    style={{ zIndex: LAYERS.MODAL + 5 }} onKeyDown={(e) => e.stopPropagation()}>
    <div className="flex w-full max-w-5xl flex-wrap items-center gap-3 rounded-xl bg-elevated px-4 py-3 text-[13px] text-fg">
      <span role="status" className="flex-1 text-fg-muted">{notice}</span>
      <button className="rounded-lg bg-cta px-3 py-2 text-cta-fg" disabled={!loaded} onClick={() => {
        try {
          const win = frame.current?.contentWindow;
          if (!win) throw new Error();
          win.focus(); win.print();
          setNotice('已请求打印。如未显示打印面板，可下载文稿。');
        } catch { setNotice('当前环境不支持打印，可以下载文稿。'); }
      }}>打印或另存为 PDF</button>
      <button onClick={() => { downloadStoryboardMarkdown(sheet.input); onDownload(); setNotice('文稿下载已发起'); }}>下载文稿</button>
      <button ref={close} onClick={onClose}>返回工程</button>
    </div>
    <iframe title="分镜脚本打印页" sandbox="allow-same-origin allow-modals" ref={frame}
      srcDoc={sheet.html} onLoad={() => ready(true)} className="w-full max-w-5xl flex-1 rounded-xl bg-white" />
  </div>, document.body);
}
