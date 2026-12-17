/**
 * Client-side HTML5 <canvas> / <video> pixel media operations & file upload validation.
 * Enables genuine pixel-accurate Crop, 2x2/3x3/4x4 Grid Split, 2D Relight Export, Resize,
 * Brush Mask Composite, and Video Frame Capture even in offline/local sandbox mode.
 */

import { API_BASE, authHeaders } from '@/api/client';
import { getCanvasStoreState } from '@/store/canvasStoreRegistry';
import { getOrCreateDevSingleton } from '@/store/devSingleton';
import type { LumenMediaNode, LumenNode, NodeModality } from '@/types/canvas';

const IMAGE_EXTS = new Set(['jpg', 'jpeg', 'png', 'webp', 'svg', 'gif']);
const VIDEO_EXTS = new Set(['mp4', 'mov', 'webm', 'm4v']);
const AUDIO_EXTS = new Set(['mp3', 'wav', 'flac', 'aac', 'ogg', 'm4a']);
const TEXT_EXTS = new Set(['txt', 'md', 'csv', 'json']);

export function validateMediaUploadFile(file: File): {
  ok: boolean;
  modality: NodeModality;
  error?: string;
} {
  const ext = (file.name.split('.').pop() || '').toLowerCase();
  const mime = (file.type || '').toLowerCase();

  if (mime.startsWith('image/') || IMAGE_EXTS.has(ext)) {
    if (file.size > 30 * 1024 * 1024) {
      return { ok: false, modality: 'image', error: `图片「${file.name}」超过 30MB 上限` };
    }
    return { ok: true, modality: 'image' };
  }
  if (mime.startsWith('video/') || VIDEO_EXTS.has(ext)) {
    if (file.size > 500 * 1024 * 1024) {
      return { ok: false, modality: 'video', error: `视频「${file.name}」超过 500MB 上限` };
    }
    return { ok: true, modality: 'video' };
  }
  if (mime.startsWith('audio/') || AUDIO_EXTS.has(ext)) {
    if (file.size > 50 * 1024 * 1024) {
      return { ok: false, modality: 'audio', error: `音频「${file.name}」超过 50MB 上限` };
    }
    return { ok: true, modality: 'audio' };
  }
  if (mime.startsWith('text/') || TEXT_EXTS.has(ext)) {
    if (file.size > 20 * 1024 * 1024) {
      return { ok: false, modality: 'text', error: `文档「${file.name}」超过 20MB 上限` };
    }
    return { ok: true, modality: 'text' };
  }
  return {
    ok: false,
    modality: 'image',
    error: `不支持的文件格式「${file.name}」（支持 JPG/PNG/WEBP、MP4/MOV、MP3/WAV/FLAC/AAC/OGG/M4A）`,
  };
}

export function loadImageElement(url: string): Promise<HTMLImageElement> {
  return new Promise((resolve, reject) => {
    const img = new Image();
    img.crossOrigin = 'anonymous';
    img.onload = () => resolve(img);
    img.onerror = () => reject(new Error('无法加载媒体源图像'));
    img.src = url;
  });
}

function canvasToPngFile(canvas: HTMLCanvasElement, filename: string): Promise<File> {
  return new Promise((resolve, reject) => {
    canvas.toBlob((blob) => {
      if (!blob) {
        reject(new Error('画布导出图像失败'));
        return;
      }
      const cleanName = filename.endsWith('.png') ? filename : `${filename}.png`;
      resolve(new File([blob], cleanName, { type: 'image/png' }));
    }, 'image/png');
  });
}

/**
 * Crop an image by normalized [0..1] rectangle (nx, ny, nw, nh).
 */
export async function cropImageToFile(
  url: string,
  normRect: { x: number; y: number; w: number; h: number },
  filename = 'cropped.png',
): Promise<File> {
  const img = await loadImageElement(url);
  const natW = Math.max(1, img.naturalWidth || img.width || 1024);
  const natH = Math.max(1, img.naturalHeight || img.height || 1024);

  const nx = Number.isFinite(normRect.x) ? Math.max(0, Math.min(1, normRect.x)) : 0;
  const ny = Number.isFinite(normRect.y) ? Math.max(0, Math.min(1, normRect.y)) : 0;
  const nw = Number.isFinite(normRect.w) ? Math.max(0, Math.min(1, normRect.w)) : 1;
  const nh = Number.isFinite(normRect.h) ? Math.max(0, Math.min(1, normRect.h)) : 1;

  const sx = Math.max(0, Math.min(natW - 1, Math.round(nx * natW)));
  const sy = Math.max(0, Math.min(natH - 1, Math.round(ny * natH)));
  const maxW = Math.max(1, natW - sx);
  const maxH = Math.max(1, natH - sy);
  const sw = Math.min(maxW, Math.max(Math.min(16, maxW), Math.round(nw * natW)));
  const sh = Math.min(maxH, Math.max(Math.min(16, maxH), Math.round(nh * natH)));

  const cvs = document.createElement('canvas');
  cvs.width = sw;
  cvs.height = sh;
  const ctx = cvs.getContext('2d');
  if (!ctx) throw new Error('浏览器不支持 2D Canvas');
  ctx.drawImage(img, sx, sy, sw, sh, 0, 0, sw, sh);
  return canvasToPngFile(cvs, filename);
}

/**
 * Split a multi-panel grid image (2x2, 3x3, 4x4) into rows * cols independent PNG files.
 */
export async function splitGridImageToFiles(
  url: string,
  rows: number,
  cols: number,
  baseTitle = '宫格切片',
): Promise<{ file: File; row: number; col: number; label: string }[]> {
  const safeRows = Number.isFinite(rows) && rows >= 1 ? Math.min(16, Math.floor(rows)) : 1;
  const safeCols = Number.isFinite(cols) && cols >= 1 ? Math.min(16, Math.floor(cols)) : 1;
  const img = await loadImageElement(url);
  const natW = Math.max(1, img.naturalWidth || img.width || 1080);
  const natH = Math.max(1, img.naturalHeight || img.height || 1080);
  const cellW = Math.max(1, Math.floor(natW / safeCols));
  const cellH = Math.max(1, Math.floor(natH / safeRows));

  const out: { file: File; row: number; col: number; label: string }[] = [];
  for (let r = 0; r < safeRows; r += 1) {
    for (let c = 0; c < safeCols; c += 1) {
      const cvs = document.createElement('canvas');
      cvs.width = Math.max(1, cellW);
      cvs.height = Math.max(1, cellH);
      const ctx = cvs.getContext('2d');
      if (!ctx) continue;
      ctx.drawImage(img, c * cellW, r * cellH, cellW, cellH, 0, 0, cvs.width, cvs.height);
      const idx = r * safeCols + c + 1;
      const label = `${baseTitle} #${String(idx).padStart(2, '0')}`;
      const file = await canvasToPngFile(cvs, `grid_${safeRows}x${safeCols}_${idx}.png`);
      out.push({ file, row: r, col: c, label });
    }
  }
  return out;
}

/**
 * Interactive 2D Studio Relight export (direct client-side export as a new node without model inference).
 */
export async function relightImageToFile(
  url: string,
  opts: {
    lightX: number; // 0..1
    lightY: number; // 0..1
    brightness: number; // 0.5..1.6
    warmth: number; // -100 (cool blue) .. +100 (warm amber)
    rimLight: number; // 0..100
  },
  filename = 'relit.png',
): Promise<File> {
  const img = await loadImageElement(url);
  const w = Math.max(1, img.naturalWidth || img.width || 1024);
  const h = Math.max(1, img.naturalHeight || img.height || 1024);

  const safeLightX = Number.isFinite(opts.lightX) ? Math.max(0, Math.min(1, opts.lightX)) : 0.5;
  const safeLightY = Number.isFinite(opts.lightY) ? Math.max(0, Math.min(1, opts.lightY)) : 0.5;
  const safeBrightness = Number.isFinite(opts.brightness)
    ? Math.max(0.1, Math.min(3, opts.brightness))
    : 1;
  const safeWarmth = Number.isFinite(opts.warmth)
    ? Math.max(-100, Math.min(100, opts.warmth))
    : 0;
  const safeRimLight = Number.isFinite(opts.rimLight)
    ? Math.max(0, Math.min(100, opts.rimLight))
    : 0;

  const cvs = document.createElement('canvas');
  cvs.width = w;
  cvs.height = h;
  const ctx = cvs.getContext('2d');
  if (!ctx) throw new Error('浏览器不支持 2D Canvas');

  ctx.filter = `brightness(${safeBrightness}) contrast(${1 + safeRimLight * 0.0018})`;
  ctx.drawImage(img, 0, 0, w, h);
  ctx.filter = 'none';

  // Directional spotlight + shadow falloff
  const lx = safeLightX * w;
  const ly = safeLightY * h;
  const radius = Math.max(1, Math.hypot(w, h) * 0.88);

  const warmR = safeWarmth >= 0 ? 255 : Math.round(255 + safeWarmth * 0.6);
  const warmG =
    safeWarmth >= 0
      ? Math.round(240 - safeWarmth * 0.25)
      : Math.round(245 + safeWarmth * 0.15);
  const warmB = safeWarmth >= 0 ? Math.round(210 - safeWarmth * 0.9) : 255;

  const spot = ctx.createRadialGradient(lx, ly, radius * 0.04, lx, ly, radius);
  spot.addColorStop(0, `rgba(${warmR}, ${warmG}, ${warmB}, 0.42)`);
  spot.addColorStop(0.5, `rgba(${warmR}, ${warmG}, ${warmB}, 0.10)`);
  spot.addColorStop(1, 'rgba(6, 9, 16, 0.52)');

  ctx.globalCompositeOperation = 'soft-light';
  ctx.fillStyle = spot;
  ctx.fillRect(0, 0, w, h);

  if (safeRimLight > 5) {
    const rimAlpha = (safeRimLight / 100) * 0.35;
    const rim = ctx.createRadialGradient(w * 0.5, h * 0.5, radius * 0.25, w * 0.5, h * 0.5, radius * 0.72);
    rim.addColorStop(0, 'rgba(255,255,255,0)');
    rim.addColorStop(1, `rgba(${warmR}, ${warmG}, ${warmB}, ${rimAlpha.toFixed(2)})`);
    ctx.globalCompositeOperation = 'screen';
    ctx.fillStyle = rim;
    ctx.fillRect(0, 0, w, h);
  }

  ctx.globalCompositeOperation = 'source-over';
  return canvasToPngFile(cvs, filename);
}

/**
 * Resize image to exact target pixel width & height.
 */
export async function resizeImageToFile(
  url: string,
  targetW: number,
  targetH: number,
  filename = 'resized.png',
): Promise<File> {
  const img = await loadImageElement(url);
  const fallbackW = img.naturalWidth || img.width || 1024;
  const fallbackH = img.naturalHeight || img.height || 1024;
  const rawW = Number.isFinite(targetW) && targetW > 0 ? targetW : fallbackW;
  const rawH = Number.isFinite(targetH) && targetH > 0 ? targetH : fallbackH;
  const w = Math.max(16, Math.min(4096, Math.round(rawW)));
  const h = Math.max(16, Math.min(4096, Math.round(rawH)));
  const cvs = document.createElement('canvas');
  cvs.width = w;
  cvs.height = h;
  const ctx = cvs.getContext('2d');
  if (!ctx) throw new Error('浏览器不支持 2D Canvas');
  ctx.drawImage(img, 0, 0, w, h);
  return canvasToPngFile(cvs, filename);
}

/**
 * Composite a user-drawn brush/annotation mask canvas onto a source image for reference upload.
 */
export async function compositeMaskOverlayToFile(
  url: string,
  maskCanvas: HTMLCanvasElement,
  filename = 'annotated_ref.png',
): Promise<File> {
  const img = await loadImageElement(url);
  const w = img.naturalWidth || img.width || 1024;
  const h = img.naturalHeight || img.height || 1024;
  const cvs = document.createElement('canvas');
  cvs.width = w;
  cvs.height = h;
  const ctx = cvs.getContext('2d');
  if (!ctx) throw new Error('浏览器不支持 2D Canvas');
  ctx.drawImage(img, 0, 0, w, h);
  ctx.drawImage(maskCanvas, 0, 0, w, h);
  return canvasToPngFile(cvs, filename);
}

/**
 * Export a binary black/white mask PNG (#000000 background, #FFFFFF where alpha > 16)
 * together with normalized percentage bounding box { x0, y0, x1, y1 } (0..100).
 */
export async function exportBinaryMaskAndBboxFromCanvas(
  maskCanvas: HTMLCanvasElement,
  filename = 'inpaint_mask.png',
): Promise<{
  maskFile: File;
  hasPixels: boolean;
  bboxPct: { x0: number; y0: number; x1: number; y1: number } | null;
}> {
  const w = Math.max(1, maskCanvas.width || 512);
  const h = Math.max(1, maskCanvas.height || 512);
  const srcCtx = maskCanvas.getContext('2d');

  const outCvs = document.createElement('canvas');
  outCvs.width = w;
  outCvs.height = h;
  const outCtx = outCvs.getContext('2d');
  if (!srcCtx || !outCtx) {
    throw new Error('浏览器不支持 2D Canvas');
  }

  const srcData = srcCtx.getImageData(0, 0, w, h);
  const pixels = srcData.data;
  const outImg = outCtx.createImageData(w, h);
  const outPixels = outImg.data;

  let minX = w;
  let minY = h;
  let maxX = -1;
  let maxY = -1;

  for (let y = 0; y < h; y += 1) {
    const rowOffset = y * w * 4;
    for (let x = 0; x < w; x += 1) {
      const idx = rowOffset + x * 4;
      const alpha = pixels[idx + 3];
      if (alpha > 16) {
        outPixels[idx] = 255;
        outPixels[idx + 1] = 255;
        outPixels[idx + 2] = 255;
        outPixels[idx + 3] = 255;
        if (x < minX) minX = x;
        if (x > maxX) maxX = x;
        if (y < minY) minY = y;
        if (y > maxY) maxY = y;
      } else {
        outPixels[idx] = 0;
        outPixels[idx + 1] = 0;
        outPixels[idx + 2] = 0;
        outPixels[idx + 3] = 255;
      }
    }
  }

  outCtx.putImageData(outImg, 0, 0);
  const maskFile = await canvasToPngFile(outCvs, filename);

  if (maxX < minX || maxY < minY) {
    return {
      maskFile,
      hasPixels: false,
      bboxPct: null,
    };
  }

  const x0 = Math.max(0, Math.min(100, Math.round((minX / w) * 100)));
  const y0 = Math.max(0, Math.min(100, Math.round((minY / h) * 100)));
  const x1 = Math.max(x0, Math.min(100, Math.round(((maxX + 1) / w) * 100)));
  const y1 = Math.max(y0, Math.min(100, Math.round(((maxY + 1) / h) * 100)));

  return {
    maskFile,
    hasPixels: true,
    bboxPct: { x0, y0, x1, y1 },
  };
}

/**
 * Export a binary black/white mask PNG (#000000 background, #FFFFFF foreground) for a Circle-to-Agent
 * normalized region / loop polygon, matching intrinsic aspect ratio (capped at 1024px, fallback 1024x1024).
 */
export async function exportRegionBinaryMaskFile(
  imageUrl: string,
  regionNorm: { x: number; y: number; w: number; h: number },
  normPolygon?: { x: number; y: number }[],
  filename = 'region_mask.png',
): Promise<{
  maskFile: File;
  bboxPct: { x0: number; y0: number; x1: number; y1: number };
}> {
  const clampInt = (min: number, max: number, val: number) =>
    Math.max(min, Math.min(max, val));

  const safeRx = Number.isFinite(regionNorm.x) ? Math.max(0, Math.min(1, regionNorm.x)) : 0;
  const safeRy = Number.isFinite(regionNorm.y) ? Math.max(0, Math.min(1, regionNorm.y)) : 0;
  const safeRw = Number.isFinite(regionNorm.w) ? Math.max(0, Math.min(1, regionNorm.w)) : 1;
  const safeRh = Number.isFinite(regionNorm.h) ? Math.max(0, Math.min(1, regionNorm.h)) : 1;

  const x0 = clampInt(0, 100, Math.round(safeRx * 100));
  const y0 = clampInt(0, 100, Math.round(safeRy * 100));
  const x1 = clampInt(x0, 100, Math.round((safeRx + safeRw) * 100));
  const y1 = clampInt(y0, 100, Math.round((safeRy + safeRh) * 100));
  const bboxPct = { x0, y0, x1, y1 };

  let w = 1024;
  let h = 1024;
  if (imageUrl) {
    try {
      const img = await Promise.race([
        loadImageElement(imageUrl),
        new Promise<null>((resolve) => window.setTimeout(() => resolve(null), 1800)),
      ]);
      if (img) {
        const natW = img.naturalWidth || img.width || 1024;
        const natH = img.naturalHeight || img.height || 1024;
        const scale = Math.min(1, 1024 / Math.max(natW, natH, 1));
        w = Math.max(16, Math.round(natW * scale));
        h = Math.max(16, Math.round(natH * scale));
      }
    } catch {
      w = 1024;
      h = 1024;
    }
  }

  const cvs = document.createElement('canvas');
  cvs.width = w;
  cvs.height = h;
  const ctx = cvs.getContext('2d');
  if (!ctx) {
    const emptyMask = new File([new Uint8Array(0)], filename.endsWith('.png') ? filename : `${filename}.png`, {
      type: 'image/png',
    });
    return { maskFile: emptyMask, bboxPct };
  }

  ctx.fillStyle = '#000000';
  ctx.fillRect(0, 0, w, h);

  const validPoly = (normPolygon ?? []).filter(
    (pt) =>
      Number.isFinite(pt.x) &&
      Number.isFinite(pt.y) &&
      pt.x >= 0 &&
      pt.x <= 1 &&
      pt.y >= 0 &&
      pt.y <= 1,
  );

  ctx.fillStyle = '#FFFFFF';
  ctx.strokeStyle = '#FFFFFF';

  if (validPoly.length >= 3) {
    ctx.beginPath();
    ctx.moveTo(validPoly[0].x * w, validPoly[0].y * h);
    for (let i = 1; i < validPoly.length; i += 1) {
      ctx.lineTo(validPoly[i].x * w, validPoly[i].y * h);
    }
    ctx.closePath();
    ctx.fill();
    ctx.lineWidth = Math.max(1, Math.round(Math.min(w, h) * 0.025));
    ctx.lineJoin = 'round';
    ctx.lineCap = 'round';
    ctx.stroke();
  } else {
    const rx = Math.max(0, Math.min(w - 1, Math.round(safeRx * w)));
    const ry = Math.max(0, Math.min(h - 1, Math.round(safeRy * h)));
    const rw = Math.max(1, Math.min(w - rx, Math.round(safeRw * w)));
    const rh = Math.max(1, Math.min(h - ry, Math.round(safeRh * h)));
    ctx.fillRect(rx, ry, rw, rh);
  }

  const maskFile = await canvasToPngFile(cvs, filename);
  return { maskFile, bboxPct };
}

export interface CaptureVideoFrameOptions {
  canvasId?: string | null;
  nodeId?: string | null;
}

/**
 * Capture a frame ('first' | 'last' | 'current') from a Video URL (or sandbox SVG fallback) into a PNG File.
 */
export async function captureVideoFrameToFile(
  url: string,
  mode: 'first' | 'last' | 'current' = 'last',
  filenamePrefix = 'video_frame',
  liveVideoEl?: HTMLVideoElement | null,
  options?: CaptureVideoFrameOptions,
): Promise<File> {
  const cleanUrl = (url || '').trim();
  if (!cleanUrl) {
    throw new Error('缺少可提取帧的视频地址');
  }
  const rawName = (filenamePrefix || 'video_frame').trim() || 'video_frame';
  const filename = rawName.toLowerCase().endsWith('.png') ? rawName : `${rawName}.png`;

  const isStaticImageFallback =
    !liveVideoEl &&
    (/^data:image\//i.test(cleanUrl) || /\.(svg|png|jpe?g|webp|gif)(\?|#|$)/i.test(cleanUrl));

  if (isStaticImageFallback) {
    // Sandbox SVG or static preview fallback — render crisp frame onto <canvas>
    const img = await loadImageElement(cleanUrl);
    const w = img.naturalWidth || img.width || 1280;
    const h = img.naturalHeight || img.height || 720;
    const cvs = document.createElement('canvas');
    cvs.width = w;
    cvs.height = h;
    const ctx = cvs.getContext('2d');
    if (!ctx) throw new Error('浏览器不支持 2D Canvas');
    ctx.drawImage(img, 0, 0, w, h);
    return canvasToPngFile(cvs, filename);
  }

  const capturedLiveTime =
    liveVideoEl && Number.isFinite(liveVideoEl.currentTime) && liveVideoEl.currentTime >= 0
      ? liveVideoEl.currentTime
      : null;
  const capturedLiveDuration =
    liveVideoEl && Number.isFinite(liveVideoEl.duration) && liveVideoEl.duration > 0
      ? liveVideoEl.duration
      : null;

  // Step 1: Fast synchronous drawImage from liveVideoEl when untainted
  if (mode === 'current' && liveVideoEl && liveVideoEl.videoWidth > 0) {
    try {
      const cvs = document.createElement('canvas');
      cvs.width = liveVideoEl.videoWidth;
      cvs.height = liveVideoEl.videoHeight;
      const ctx = cvs.getContext('2d');
      if (!ctx) throw new Error('浏览器不支持 2D Canvas');
      ctx.drawImage(liveVideoEl, 0, 0, cvs.width, cvs.height);
      return await canvasToPngFile(cvs, filename);
    } catch {
      // Live video element may lack crossOrigin and taint the canvas; fall through to offscreen pipeline
    }
  }

  const atEnd = mode === 'last';

  const decodeVideoFrameFromSrc = (srcUrl: string, useAnonymousCors: boolean): Promise<File> =>
    new Promise((resolve, reject) => {
      let settled = false;
      const vid = document.createElement('video');
      if (useAnonymousCors) {
        vid.crossOrigin = 'anonymous';
      }
      vid.muted = true;
      vid.playsInline = true;
      vid.preload = 'auto';

      const cleanup = () => {
        window.clearTimeout(timer);
        vid.onloadedmetadata = null;
        vid.onloadeddata = null;
        vid.onseeked = null;
        vid.onerror = null;
        try {
          vid.pause();
          vid.removeAttribute('src');
          vid.load();
        } catch {
          // ignore decoder teardown errors
        }
      };

      const exportCurrentFrame = async () => {
        if (settled) return;
        settled = true;
        try {
          const cvs = document.createElement('canvas');
          cvs.width = vid.videoWidth || 1280;
          cvs.height = vid.videoHeight || 720;
          const ctx = cvs.getContext('2d');
          if (!ctx) throw new Error('浏览器不支持 2D Canvas');
          ctx.drawImage(vid, 0, 0, cvs.width, cvs.height);
          const file = await canvasToPngFile(cvs, filename);
          cleanup();
          resolve(file);
        } catch (err) {
          cleanup();
          reject(err instanceof Error ? err : new Error('导出视频帧失败'));
        }
      };

      const timer = window.setTimeout(() => {
        if (settled) return;
        settled = true;
        cleanup();
        reject(new Error('读取视频帧超时'));
      }, 10000);

      let waitingForDataAtZero = false;

      vid.onloadedmetadata = () => {
        if (settled) return;
        const dur =
          Number.isFinite(vid.duration) && vid.duration > 0
            ? vid.duration
            : capturedLiveDuration !== null
              ? capturedLiveDuration
              : 1;
        const targetSec = atEnd
          ? Math.max(0, dur - 0.08)
          : mode === 'first'
            ? Math.min(0.05, dur)
            : capturedLiveTime !== null
              ? Math.min(dur, capturedLiveTime)
              : dur * 0.5;
        const clampedTarget = Math.max(0.001, Math.min(dur, targetSec));
        try {
          if (Math.abs(vid.currentTime - clampedTarget) < 0.0005) {
            if (vid.readyState >= 2) {
              void exportCurrentFrame();
            } else {
              waitingForDataAtZero = true;
            }
            return;
          }
          vid.currentTime = clampedTarget;
        } catch (err) {
          settled = true;
          cleanup();
          reject(err instanceof Error ? err : new Error('定位视频帧失败'));
        }
      };

      vid.onloadeddata = () => {
        if (waitingForDataAtZero && !settled) {
          void exportCurrentFrame();
        }
      };

      vid.onseeked = () => {
        void exportCurrentFrame();
      };

      vid.onerror = () => {
        if (settled) return;
        settled = true;
        cleanup();
        reject(new Error('读取视频帧失败'));
      };

      vid.src = srcUrl;
    });

  let lastErr: unknown = null;

  // Step 2: Direct offscreen <video> decode
  try {
    return await decodeVideoFrameFromSrc(
      cleanUrl,
      !cleanUrl.startsWith('blob:') && !cleanUrl.startsWith('data:'),
    );
  } catch (err) {
    lastErr = err;
  }

  const isHttpUrl = /^https?:\/\//i.test(cleanUrl);

  // Step 3: Bypass Chromium non-CORS HTTP cache poisoning on presigned TOS/S3 URLs without mutating query string
  if (isHttpUrl) {
    try {
      const res = await fetch(cleanUrl, {
        mode: 'cors',
        credentials: 'omit',
        cache: 'reload',
      });
      const ct = (res.headers.get('content-type') || '').toLowerCase();
      if (!res.ok || ct.includes('text/html')) {
        throw new Error(`CORS reload fetch failed (${res.status})`);
      }
      const blob = await res.blob();
      if (!blob || blob.size <= 0) {
        throw new Error('视频流为空');
      }
      const objUrl = URL.createObjectURL(blob);
      try {
        return await decodeVideoFrameFromSrc(objUrl, false);
      } finally {
        URL.revokeObjectURL(objUrl);
      }
    } catch (err) {
      lastErr = err;
    }
  }

  // Step 4: Authenticated backend `/assets/download-proxy` fallback when vendor CDN / TOS bucket lacks CORS headers
  if (isHttpUrl) {
    try {
      const qs = new URLSearchParams({ url: cleanUrl });
      const effCanvasId = (options?.canvasId || getCanvasStoreState()?.activeCanvasId || '').trim();
      if (effCanvasId) {
        qs.set('canvas_id', effCanvasId);
      }
      const effNodeId = (options?.nodeId || '').trim();
      if (effNodeId) {
        qs.set('node_id', effNodeId);
      }
      const proxyRes = await fetch(`${API_BASE}/assets/download-proxy?${qs.toString()}`, {
        credentials: 'include',
        headers: authHeaders(),
      });
      const ct = (proxyRes.headers.get('content-type') || '').toLowerCase();
      if (!proxyRes.ok || ct.includes('text/html')) {
        throw new Error(`代理读取视频失败 (${proxyRes.status})`);
      }
      const blob = await proxyRes.blob();
      if (!blob || blob.size <= 0) {
        throw new Error('代理视频流为空');
      }
      const objUrl = URL.createObjectURL(blob);
      try {
        return await decodeVideoFrameFromSrc(objUrl, false);
      } finally {
        URL.revokeObjectURL(objUrl);
      }
    } catch (err) {
      lastErr = err;
    }
  }

  throw lastErr instanceof Error ? lastErr : new Error('读取视频帧失败');
}

const VIDEO_FILE_URL_RE = /\.(mp4|mov|webm|m4v)(\?|#|$)/i;

/**
 * Check whether a canvas node is a visible, playable video MediaNode.
 * Extracted out of StoryboardPlayerModal so SharedCanvasView does not pull editor chunks (`FE-P1-4`).
 */
export function isPlayableCanvasVideoNode(node: LumenNode): node is LumenMediaNode {
  if (node.type !== 'mediaNode' || node.hidden || node.data.modality !== 'video') {
    return false;
  }
  const url = node.data.output?.url || '';
  const mime = node.data.output?.mime_type || '';
  return (
    Boolean(url) &&
    (mime.startsWith('video/') || /^blob:/i.test(url) || VIDEO_FILE_URL_RE.test(url))
  );
}

/**
 * Guard against legacy video nodes whose `thumbnail_url` is empty, identical to the video URL,
 * or points directly to a video container (`.mp4/.mov/.webm/.m4v`), which breaks `<img>` rendering (`FE-C-P0-4`).
 */
export function hasRealVideoPosterUrl(
  posterUrl?: string | null,
  videoUrl?: string | null,
): boolean {
  const cleanPoster = (posterUrl || '').trim();
  if (!cleanPoster) return false;
  const cleanVideo = (videoUrl || '').trim();
  if (cleanVideo && cleanPoster === cleanVideo) return false;
  if (VIDEO_FILE_URL_RE.test(cleanPoster)) return false;
  return true;
}

const MAX_POSTER_CACHE_ENTRIES = 120;
const MAX_CONCURRENT_POSTER_EXTRACTIONS = 2;

interface PosterQueueJob {
  videoUrl: string;
  epoch: number;
  resolve: (url: string | null) => void;
}

interface PosterCacheBag {
  videoPosterLruCache: Map<string, string | null>;
  inFlightPosterRequests: Map<string, Promise<string | null>>;
  posterExtractionQueue: PosterQueueJob[];
  activePosterExtractions: number;
  cacheEpoch: number;
}

const posterBag = getOrCreateDevSingleton<PosterCacheBag>('mediaTools:videoPosterCache', () => ({
  videoPosterLruCache: new Map<string, string | null>(),
  inFlightPosterRequests: new Map<string, Promise<string | null>>(),
  posterExtractionQueue: [],
  activePosterExtractions: 0,
  cacheEpoch: 0,
}));

function revokeBlobUrlSafely(url: string | null | undefined): void {
  if (url && url.startsWith('blob:')) {
    try {
      URL.revokeObjectURL(url);
    } catch {
      // ignore
    }
  }
}

export function clearVideoPosterLruCache(): void {
  posterBag.cacheEpoch += 1;
  for (const val of posterBag.videoPosterLruCache.values()) {
    revokeBlobUrlSafely(val);
  }
  posterBag.videoPosterLruCache.clear();
  posterBag.inFlightPosterRequests.clear();
  while (posterBag.posterExtractionQueue.length > 0) {
    const job = posterBag.posterExtractionQueue.shift();
    job?.resolve(null);
  }
}

function setPosterCacheEntry(videoUrl: string, posterUrl: string | null): void {
  const cache = posterBag.videoPosterLruCache;
  if (cache.has(videoUrl)) {
    const prev = cache.get(videoUrl);
    if (prev && prev !== posterUrl) {
      revokeBlobUrlSafely(prev);
    }
    cache.delete(videoUrl);
  }
  cache.set(videoUrl, posterUrl);
  while (cache.size > MAX_POSTER_CACHE_ENTRIES) {
    const oldest = cache.entries().next().value as [string, string | null] | undefined;
    if (!oldest) break;
    const [oldestKey, oldestVal] = oldest;
    cache.delete(oldestKey);
    revokeBlobUrlSafely(oldestVal);
  }
}

function extractSingleVideoPosterFrame(videoUrl: string): Promise<string | null> {
  if (typeof document === 'undefined' || typeof window === 'undefined') {
    return Promise.resolve(null);
  }
  return new Promise<string | null>((resolve) => {
    let settled = false;
    const vid = document.createElement('video');
    vid.crossOrigin = 'anonymous';
    vid.muted = true;
    vid.playsInline = true;
    vid.preload = 'metadata';

    const cleanup = () => {
      window.clearTimeout(timer);
      vid.onloadedmetadata = null;
      vid.onloadeddata = null;
      vid.onseeked = null;
      vid.onerror = null;
      try {
        vid.pause();
        vid.removeAttribute('src');
        vid.load();
      } catch {
        // ignore decoder teardown errors
      }
    };

    const finish = (result: string | null) => {
      if (settled) return;
      settled = true;
      cleanup();
      resolve(result);
    };

    const drawAndFinish = () => {
      if (settled) return;
      const vw = vid.videoWidth || 0;
      const vh = vid.videoHeight || 0;
      if (vw <= 0 || vh <= 0) {
        finish(null);
        return;
      }
      try {
        const maxEdge = 640;
        const scale = Math.min(1, maxEdge / Math.max(vw, vh));
        const cw = Math.max(16, Math.round(vw * scale));
        const ch = Math.max(16, Math.round(vh * scale));
        const cvs = document.createElement('canvas');
        cvs.width = cw;
        cvs.height = ch;
        const ctx = cvs.getContext('2d');
        if (!ctx) {
          finish(null);
          return;
        }
        ctx.drawImage(vid, 0, 0, cw, ch);
        cvs.toBlob(
          (blob) => {
            if (settled || !blob) {
              finish(null);
              return;
            }
            try {
              finish(URL.createObjectURL(blob));
            } catch {
              finish(null);
            }
          },
          'image/jpeg',
          0.82,
        );
      } catch {
        // Cross-origin tainted canvas or decode error
        finish(null);
      }
    };

    const timer = window.setTimeout(() => {
      finish(null);
    }, 8000);

    let sought = false;
    vid.onloadedmetadata = () => {
      if (settled) return;
      const dur = Number.isFinite(vid.duration) && vid.duration > 0 ? vid.duration : 0;
      const targetSec = dur > 0 ? Math.min(0.05, Math.max(0.001, dur * 0.02)) : 0;
      if (targetSec > 0) {
        sought = true;
        try {
          vid.currentTime = targetSec;
          return;
        } catch {
          sought = false;
        }
      }
      if (vid.readyState >= 2) {
        drawAndFinish();
      }
    };

    vid.onseeked = () => {
      drawAndFinish();
    };

    vid.onloadeddata = () => {
      if (!sought) {
        drawAndFinish();
      }
    };

    vid.onerror = () => {
      finish(null);
    };

    vid.src = videoUrl;
  });
}

function pumpPosterExtractionQueue(): void {
  while (
    posterBag.activePosterExtractions < MAX_CONCURRENT_POSTER_EXTRACTIONS &&
    posterBag.posterExtractionQueue.length > 0
  ) {
    const job = posterBag.posterExtractionQueue.shift()!;
    if (job.epoch !== posterBag.cacheEpoch) {
      job.resolve(null);
      continue;
    }
    posterBag.activePosterExtractions += 1;
    void extractSingleVideoPosterFrame(job.videoUrl)
      .then((posterUrl) => {
        if (job.epoch !== posterBag.cacheEpoch) {
          revokeBlobUrlSafely(posterUrl);
          job.resolve(null);
          return;
        }
        setPosterCacheEntry(job.videoUrl, posterUrl);
        job.resolve(posterUrl);
      })
      .catch(() => {
        if (job.epoch === posterBag.cacheEpoch) {
          setPosterCacheEntry(job.videoUrl, null);
        }
        job.resolve(null);
      })
      .finally(() => {
        posterBag.activePosterExtractions = Math.max(0, posterBag.activePosterExtractions - 1);
        pumpPosterExtractionQueue();
      });
  }
}

/**
 * Synchronously read an already-cached offscreen poster snapshot (promotes LRU order).
 * Returns `undefined` on cache miss, `null` if extraction previously failed, or a `blob:` URL string.
 */
export function getCachedVideoPosterSnapshot(videoUrl: string): string | null | undefined {
  const cleanUrl = (videoUrl || '').trim();
  const cache = posterBag.videoPosterLruCache;
  if (!cleanUrl || !cache.has(cleanUrl)) return undefined;
  const hit = cache.get(cleanUrl) ?? null;
  cache.delete(cleanUrl);
  cache.set(cleanUrl, hit);
  return hit;
}

/**
 * Concurrency-limited (max 2 concurrent) offscreen `<video preload="metadata">` -> `<canvas>`
 * 1st-frame poster snapshot with bounded LRU cache (120 entries, revoking evicted blob URLs).
 * Immediately tears down the `<video>` element (`src = ''`, `load()`) so 0 WebMediaPlayers stay resident.
 */
export function requestVideoPosterSnapshot(videoUrl: string): Promise<string | null> {
  const cleanUrl = (videoUrl || '').trim();
  if (!cleanUrl) return Promise.resolve(null);

  const cached = getCachedVideoPosterSnapshot(cleanUrl);
  if (cached !== undefined) {
    return Promise.resolve(cached);
  }

  const existing = posterBag.inFlightPosterRequests.get(cleanUrl);
  if (existing) {
    return existing;
  }

  const epoch = posterBag.cacheEpoch;
  const promise = new Promise<string | null>((resolve) => {
    posterBag.posterExtractionQueue.push({ videoUrl: cleanUrl, epoch, resolve });
    pumpPosterExtractionQueue();
  }).finally(() => {
    if (posterBag.inFlightPosterRequests.get(cleanUrl) === promise) {
      posterBag.inFlightPosterRequests.delete(cleanUrl);
    }
  });

  posterBag.inFlightPosterRequests.set(cleanUrl, promise);
  return promise;
}
