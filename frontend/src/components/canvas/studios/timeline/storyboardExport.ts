/**
 * Storyboard sheet exports (Markdown + printable PDF view), moved from the legacy StoryboardPlayerModal.
 */
import type { LumenMediaNode } from '@/types/canvas';
import {
  captureOffscreenVideoPosterDataUrl,
  downloadTextFile,
  resolveAbsoluteAssetUrl,
  resolveShotAspectRatio,
  sanitizeFileBase,
} from './canvasMedia';

export interface StoryboardShot {
  node: LumenMediaNode;
  title: string;
  startSec: number;
  durationSec: number;
}

export interface StoryboardExportInput {
  canvasTitle: string;
  sheetTitle: string;
  shots: StoryboardShot[];
  totalDurationSec: number;
  audioTitles: string[];
  subtitleText: string;
  subtitleTitle?: string;
}

function formatDurationClock(sec: number): string {
  const safe = Math.max(0, Math.round(sec));
  const m = Math.floor(safe / 60);
  const s = safe % 60;
  return `${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`;
}

function escapeHtml(raw: string): string {
  return raw
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

function escapeMarkdownTableCell(raw: string): string {
  return raw.replace(/\|/g, '\\|').replace(/\r?\n+/g, ' ').trim();
}

export function downloadStoryboardMarkdown(input: StoryboardExportInput): void {
  const { canvasTitle, sheetTitle, shots, totalDurationSec } = input;
  const exportedAt = new Date().toLocaleString('zh-CN', { hour12: false });
  const lines: string[] = [];
  lines.push(`# ${sheetTitle}`, '');
  lines.push(`- **所属画布**：${canvasTitle || '未命名画布'}`);
  lines.push(`- **镜头总数**：${shots.length} 镜`);
  lines.push(`- **预计总时长**：${formatDurationClock(totalDurationSec)}（约 ${totalDurationSec.toFixed(1)}s）`);
  lines.push(`- **导出时间**：${exportedAt}`);
  if (input.audioTitles.length > 0) lines.push(`- **音轨**：${input.audioTitles.join('、')}`);
  if (input.subtitleTitle) lines.push(`- **台词字幕**：${input.subtitleTitle}`);
  lines.push('', '## 分镜总览表', '');
  lines.push('| 镜号 | 标题 | 时长 | 画幅 | 画面与运镜提示词 |');
  lines.push('| --- | --- | --- | --- | --- |');
  shots.forEach((shot, idx) => {
    lines.push(
      `| #${String(idx + 1).padStart(2, '0')} | ${escapeMarkdownTableCell(shot.title || `镜头 ${idx + 1}`)} | ${shot.durationSec.toFixed(1)}s | ${escapeMarkdownTableCell(resolveShotAspectRatio(shot.node))} | ${escapeMarkdownTableCell(shot.node.data.prompt || '—')} |`,
    );
  });
  lines.push('', '## 逐镜创作明细', '');
  shots.forEach((shot, idx) => {
    const modelId =
      shot.node.data.output?.model_id ||
      shot.node.data.model ||
      (shot.node.data.modality === 'image' ? '图片素材' : '默认视频模型');
    lines.push(`### 镜头 ${String(idx + 1).padStart(2, '0')} · ${shot.title || `镜头 ${idx + 1}`}`);
    lines.push(
      `- **时间码**：\`${formatDurationClock(shot.startSec)} – ${formatDurationClock(shot.startSec + shot.durationSec)}\`（${shot.durationSec.toFixed(1)}s）`,
    );
    lines.push(`- **画幅 / 模型**：${resolveShotAspectRatio(shot.node)} · ${modelId}`);
    if (shot.node.data.prompt?.trim()) lines.push(`- **画面与运镜提示词**：${shot.node.data.prompt.trim()}`);
    lines.push('');
  });
  if (input.subtitleText.trim()) {
    lines.push('## 台词字幕', '', '```text', input.subtitleText.trim(), '```', '');
  }
  const base = sanitizeFileBase(canvasTitle || '分镜', '分镜');
  downloadTextFile(`${base}_分镜脚本.md`, lines.join('\n'), 'text/markdown;charset=utf-8');
}

/** Opens a printable HTML storyboard sheet (user saves as PDF). Returns false when popup was blocked. */
export async function openStoryboardPdfSheet(input: StoryboardExportInput): Promise<boolean> {
  const { canvasTitle, sheetTitle, shots, totalDurationSec } = input;
  const posterUrls = await Promise.all(
    shots.map(async (shot) => {
      if (shot.node.data.modality === 'image') {
        const imgUrl = shot.node.data.output?.url || shot.node.data.output?.thumbnail_url || '';
        return imgUrl ? resolveAbsoluteAssetUrl(imgUrl) : '';
      }
      const rawThumb = shot.node.data.output?.thumbnail_url || shot.node.data.output?.first_frame_url || '';
      const isStaticThumb = Boolean(rawThumb) && !/\.(mp4|mov|webm|m4v)(\?|$)/i.test(rawThumb);
      if (isStaticThumb) return resolveAbsoluteAssetUrl(rawThumb);
      const vidUrl = shot.node.data.output?.url || '';
      if (vidUrl) {
        const captured = await captureOffscreenVideoPosterDataUrl(vidUrl);
        if (captured) return captured;
      }
      return '';
    }),
  );
  const exportedAt = new Date().toLocaleString('zh-CN', { hour12: false });
  const originBase = escapeHtml(`${window.location.origin}/`);

  const shotCardsHtml = shots
    .map((shot, idx) => {
      const shotNo = String(idx + 1).padStart(2, '0');
      const title = escapeHtml(shot.title || `镜头 ${idx + 1}`);
      const ratio = escapeHtml(resolveShotAspectRatio(shot.node));
      const timeRange = escapeHtml(
        `${formatDurationClock(shot.startSec)} – ${formatDurationClock(shot.startSec + shot.durationSec)} (${shot.durationSec.toFixed(1)}s)`,
      );
      const prompt = escapeHtml(shot.node.data.prompt?.trim() || '（未填写画面提示词）');
      const poster = posterUrls[idx] ? escapeHtml(posterUrls[idx]) : '';
      const mediaHtml = poster
        ? `<img src="${poster}" alt="SHOT ${shotNo}" class="shot-img" />`
        : `<div class="shot-placeholder"><span>SHOT ${shotNo}</span></div>`;
      return `
        <article class="shot-card">
          <div class="shot-thumb-wrap">${mediaHtml}<span class="shot-badge">#${shotNo}</span></div>
          <div class="shot-body">
            <div class="shot-head">
              <h3 class="shot-title">${title}</h3>
              <div class="shot-meta"><span class="pill">${timeRange}</span><span class="pill">${ratio}</span></div>
            </div>
            <p class="shot-prompt">${prompt}</p>
          </div>
        </article>`;
    })
    .join('\n');

  const appendix =
    input.audioTitles.length > 0 || input.subtitleText.trim()
      ? `<section class="appendix"><h2>音轨与台词字幕配置</h2>${
          input.audioTitles.length > 0
            ? `<p><strong>音轨：</strong>${escapeHtml(input.audioTitles.join('、'))}</p>`
            : ''
        }${
          input.subtitleText.trim()
            ? `<p><strong>字幕：</strong>${escapeHtml(input.subtitleTitle || '时间轴字幕')}</p><pre class="sub-box">${escapeHtml(input.subtitleText.trim())}</pre>`
            : ''
        }</section>`
      : '';

  const htmlDoc = `<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <base href="${originBase}" />
  <title>${escapeHtml(sheetTitle)}</title>
  <style>
    @page { size: A4 portrait; margin: 12mm; }
    * { box-sizing: border-box; -webkit-print-color-adjust: exact; print-color-adjust: exact; }
    body { margin: 0; padding: 24px 28px 40px; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", sans-serif; color: #15171b; background: #f8f8f6; }
    .sheet { max-width: 920px; margin: 0 auto; background: #ffffff; border: 1px solid #e5e7eb; border-radius: 16px; padding: 28px 30px; }
    .toolbar { max-width: 920px; margin: 0 auto 14px; display: flex; justify-content: space-between; align-items: center; gap: 12px; }
    .print-btn { appearance: none; border: 0; border-radius: 999px; background: #111318; color: #ffffff; font-size: 13px; font-weight: 600; padding: 8px 18px; cursor: pointer; }
    .sheet-header { display: flex; justify-content: space-between; align-items: flex-start; gap: 16px; padding-bottom: 16px; border-bottom: 2px solid #15171b; margin-bottom: 20px; }
    .sheet-header h1 { margin: 0 0 6px; font-size: 20px; letter-spacing: -0.02em; }
    .subline { margin: 0; font-size: 12px; color: #5c6069; }
    .summary-pills { display: flex; flex-wrap: wrap; gap: 6px; justify-content: flex-end; }
    .pill { display: inline-block; padding: 3px 9px; border-radius: 6px; background: #efefec; border: 1px solid #e5e7eb; font-size: 11px; font-weight: 600; color: #374151; white-space: nowrap; font-variant-numeric: tabular-nums; }
    .shot-list { display: flex; flex-direction: column; gap: 12px; }
    .shot-card { display: grid; grid-template-columns: 220px 1fr; gap: 16px; border: 1px solid #e5e7eb; border-radius: 12px; padding: 12px; background: #ffffff; break-inside: avoid; page-break-inside: avoid; }
    .shot-thumb-wrap { position: relative; width: 100%; aspect-ratio: 16 / 9; border-radius: 8px; overflow: hidden; background: #0b0c0f; border: 1px solid #e5e7eb; }
    .shot-img { width: 100%; height: 100%; object-fit: cover; display: block; }
    .shot-placeholder { width: 100%; height: 100%; display: flex; align-items: center; justify-content: center; background: linear-gradient(135deg, #101115 0%, #1b1d23 100%); color: #a3a6ae; font-size: 12px; font-weight: 700; letter-spacing: 0.08em; }
    .shot-badge { position: absolute; top: 6px; left: 6px; padding: 2px 7px; border-radius: 6px; background: rgba(11, 12, 15, 0.78); color: #ffffff; font-size: 11px; font-weight: 700; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }
    .shot-body { display: flex; flex-direction: column; gap: 8px; min-width: 0; }
    .shot-head { display: flex; justify-content: space-between; align-items: flex-start; gap: 8px; flex-wrap: wrap; }
    .shot-title { margin: 0; font-size: 14px; font-weight: 700; color: #15171b; }
    .shot-meta { display: flex; gap: 6px; flex-wrap: wrap; }
    .shot-prompt { margin: 0; font-size: 12px; line-height: 1.6; color: #374151; white-space: pre-wrap; word-break: break-word; }
    .appendix { margin-top: 20px; padding-top: 14px; border-top: 1px solid #e5e7eb; font-size: 12px; color: #374151; break-inside: avoid; }
    .appendix h2 { margin: 0 0 8px; font-size: 14px; color: #15171b; }
    .sub-box { margin: 8px 0 0; padding: 10px 12px; border-radius: 8px; background: #f8f8f6; border: 1px solid #e5e7eb; font-size: 11px; line-height: 1.5; white-space: pre-wrap; word-break: break-word; }
    @media print { body { background: #ffffff; padding: 0; } .no-print { display: none !important; } .sheet { border: 0; border-radius: 0; padding: 0; max-width: none; } }
  </style>
</head>
<body>
  <div class="toolbar no-print">
    <span class="subline">提示：在打印面板中选择「另存为 PDF」即可导出高清图文分镜单</span>
    <button type="button" class="print-btn" onclick="window.print()">打印 / 另存为 PDF</button>
  </div>
  <main class="sheet">
    <header class="sheet-header">
      <div>
        <h1>${escapeHtml(sheetTitle)}</h1>
        <p class="subline">画布：${escapeHtml(canvasTitle || '当前画布')} · 导出于 ${escapeHtml(exportedAt)}</p>
      </div>
      <div class="summary-pills">
        <span class="pill">共 ${shots.length} 镜</span>
        <span class="pill">总时长 ${escapeHtml(formatDurationClock(totalDurationSec))}</span>
      </div>
    </header>
    <section class="shot-list">${shotCardsHtml}</section>
    ${appendix}
  </main>
  <script>
    (function () {
      var printed = false;
      function triggerPrint() { if (printed) return; printed = true; window.focus(); window.print(); }
      window.addEventListener('load', function () { setTimeout(triggerPrint, 280); });
      setTimeout(triggerPrint, 1200);
    })();
  </script>
</body>
</html>`;

  const htmlBlob = new Blob([htmlDoc], { type: 'text/html;charset=utf-8' });
  const blobUrl = URL.createObjectURL(htmlBlob);
  const win = window.open(blobUrl, '_blank');
  if (!win) {
    URL.revokeObjectURL(blobUrl);
    return false;
  }
  window.setTimeout(() => URL.revokeObjectURL(blobUrl), 60_000);
  return true;
}
