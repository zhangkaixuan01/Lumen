/**
 * Client-side HTML5 <canvas> / <video> pixel media operations & file upload validation.
 * Enables genuine pixel-accurate Crop, 2x2/3x3/4x4 Grid Split, 2D Relight Export, Resize,
 * Brush Mask Composite, and Video Frame Capture even in offline/local sandbox mode.
 */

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
  const natW = img.naturalWidth || img.width || 1024;
  const natH = img.naturalHeight || img.height || 1024;

  const sx = Math.max(0, Math.round(normRect.x * natW));
  const sy = Math.max(0, Math.round(normRect.y * natH));
  const sw = Math.max(16, Math.min(natW - sx, Math.round(normRect.w * natW)));
  const sh = Math.max(16, Math.min(natH - sy, Math.round(normRect.h * natH)));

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
  const img = await loadImageElement(url);
  const natW = img.naturalWidth || img.width || 1080;
  const natH = img.naturalHeight || img.height || 1080;
  const cellW = Math.floor(natW / cols);
  const cellH = Math.floor(natH / rows);

  const out: { file: File; row: number; col: number; label: string }[] = [];
  for (let r = 0; r < rows; r += 1) {
    for (let c = 0; c < cols; c += 1) {
      const cvs = document.createElement('canvas');
      cvs.width = Math.max(16, cellW);
      cvs.height = Math.max(16, cellH);
      const ctx = cvs.getContext('2d');
      if (!ctx) continue;
      ctx.drawImage(img, c * cellW, r * cellH, cellW, cellH, 0, 0, cellW, cellH);
      const idx = r * cols + c + 1;
      const label = `${baseTitle} #${String(idx).padStart(2, '0')}`;
      const file = await canvasToPngFile(cvs, `grid_${rows}x${cols}_${idx}.png`);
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
  const w = img.naturalWidth || img.width || 1024;
  const h = img.naturalHeight || img.height || 1024;

  const cvs = document.createElement('canvas');
  cvs.width = w;
  cvs.height = h;
  const ctx = cvs.getContext('2d');
  if (!ctx) throw new Error('浏览器不支持 2D Canvas');

  ctx.filter = `brightness(${opts.brightness}) contrast(${1 + opts.rimLight * 0.0018})`;
  ctx.drawImage(img, 0, 0, w, h);
  ctx.filter = 'none';

  // Directional spotlight + shadow falloff
  const lx = opts.lightX * w;
  const ly = opts.lightY * h;
  const radius = Math.hypot(w, h) * 0.88;

  const warmR = opts.warmth >= 0 ? 255 : Math.round(255 + opts.warmth * 0.6);
  const warmG = opts.warmth >= 0 ? Math.round(240 - opts.warmth * 0.25) : Math.round(245 + opts.warmth * 0.15);
  const warmB = opts.warmth >= 0 ? Math.round(210 - opts.warmth * 0.9) : 255;

  const spot = ctx.createRadialGradient(lx, ly, radius * 0.04, lx, ly, radius);
  spot.addColorStop(0, `rgba(${warmR}, ${warmG}, ${warmB}, 0.42)`);
  spot.addColorStop(0.5, `rgba(${warmR}, ${warmG}, ${warmB}, 0.10)`);
  spot.addColorStop(1, 'rgba(6, 9, 16, 0.52)');

  ctx.globalCompositeOperation = 'soft-light';
  ctx.fillStyle = spot;
  ctx.fillRect(0, 0, w, h);

  if (opts.rimLight > 5) {
    const rimAlpha = (opts.rimLight / 100) * 0.35;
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
  const w = Math.max(16, Math.min(4096, Math.round(targetW)));
  const h = Math.max(16, Math.min(4096, Math.round(targetH)));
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

  const x0 = clampInt(0, 100, Math.round(regionNorm.x * 100));
  const y0 = clampInt(0, 100, Math.round(regionNorm.y * 100));
  const x1 = clampInt(x0, 100, Math.round((regionNorm.x + regionNorm.w) * 100));
  const y1 = clampInt(y0, 100, Math.round((regionNorm.y + regionNorm.h) * 100));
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
    const rx = Math.max(0, Math.min(w - 1, Math.round(regionNorm.x * w)));
    const ry = Math.max(0, Math.min(h - 1, Math.round(regionNorm.y * h)));
    const rw = Math.max(1, Math.min(w - rx, Math.round(regionNorm.w * w)));
    const rh = Math.max(1, Math.min(h - ry, Math.round(regionNorm.h * h)));
    ctx.fillRect(rx, ry, rw, rh);
  }

  const maskFile = await canvasToPngFile(cvs, filename);
  return { maskFile, bboxPct };
}

/**
 * Capture a frame ('current' | 'first' | 'last') from a Video URL (or sandbox SVG fallback) into a PNG File.
 */
export async function captureVideoFrameToFile(
  url: string,
  mode: 'current' | 'first' | 'last',
  liveVideoEl?: HTMLVideoElement | null,
  filename = 'frame.png',
): Promise<File> {
  const isRealVideo =
    Boolean(liveVideoEl) ||
    /^blob:/i.test(url) ||
    /\.(mp4|mov|webm|m4v)(\?|$)/i.test(url);

  if (!isRealVideo) {
    // Sandbox SVG or static preview fallback — render crisp frame onto <canvas>
    const img = await loadImageElement(url);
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
      // Live video element may lack crossOrigin and taint the canvas; fall through to anonymous offscreen video
    }
  }

  const atEnd = mode === 'last';

  return new Promise((resolve, reject) => {
    let settled = false;
    const vid = document.createElement('video');
    vid.crossOrigin = 'anonymous';
    vid.muted = true;
    vid.playsInline = true;
    vid.preload = 'auto';

    const cleanup = () => {
      window.clearTimeout(timer);
      vid.onloadedmetadata = null;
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

    const timer = window.setTimeout(() => {
      if (settled) return;
      settled = true;
      cleanup();
      reject(new Error('读取视频帧超时'));
    }, 8000);

    vid.onloadedmetadata = () => {
      if (settled) return;
      const liveDur = liveVideoEl?.duration;
      const dur =
        Number.isFinite(vid.duration) && vid.duration > 0
          ? vid.duration
          : typeof liveDur === 'number' && Number.isFinite(liveDur) && liveDur > 0
            ? liveDur
            : 1;
      const hasValidLiveTime =
        !atEnd &&
        mode === 'current' &&
        Boolean(liveVideoEl) &&
        Number.isFinite(liveVideoEl!.currentTime) &&
        liveVideoEl!.currentTime >= 0;
      const targetSec = atEnd
        ? Math.max(0, dur - 0.08)
        : mode === 'first'
          ? Math.min(0.05, dur)
          : hasValidLiveTime
            ? Math.min(dur, liveVideoEl!.currentTime)
            : dur * 0.5;
      try {
        vid.currentTime = Math.max(0.001, Math.min(dur, targetSec));
      } catch (err) {
        settled = true;
        cleanup();
        reject(err instanceof Error ? err : new Error('定位视频帧失败'));
      }
    };

    vid.onseeked = async () => {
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
        reject(err);
      }
    };

    vid.onerror = () => {
      if (settled) return;
      settled = true;
      cleanup();
      reject(new Error('读取视频帧失败'));
    };

    vid.src = url;
  });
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

const videoPosterLruCache = new Map<string, string | null>();
const inFlightPosterRequests = new Map<string, Promise<string | null>>();

interface PosterQueueJob {
  videoUrl: string;
  resolve: (url: string | null) => void;
}

const posterExtractionQueue: PosterQueueJob[] = [];
let activePosterExtractions = 0;

function setPosterCacheEntry(videoUrl: string, posterUrl: string | null): void {
  if (videoPosterLruCache.has(videoUrl)) {
    const prev = videoPosterLruCache.get(videoUrl);
    if (prev && prev !== posterUrl && prev.startsWith('blob:')) {
      try {
        URL.revokeObjectURL(prev);
      } catch {
        // ignore
      }
    }
    videoPosterLruCache.delete(videoUrl);
  }
  videoPosterLruCache.set(videoUrl, posterUrl);
  while (videoPosterLruCache.size > MAX_POSTER_CACHE_ENTRIES) {
    const oldest = videoPosterLruCache.entries().next().value as [string, string | null] | undefined;
    if (!oldest) break;
    const [oldestKey, oldestVal] = oldest;
    videoPosterLruCache.delete(oldestKey);
    if (oldestVal && oldestVal.startsWith('blob:')) {
      try {
        URL.revokeObjectURL(oldestVal);
      } catch {
        // ignore
      }
    }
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
    activePosterExtractions < MAX_CONCURRENT_POSTER_EXTRACTIONS &&
    posterExtractionQueue.length > 0
  ) {
    const job = posterExtractionQueue.shift()!;
    activePosterExtractions += 1;
    void extractSingleVideoPosterFrame(job.videoUrl)
      .then((posterUrl) => {
        setPosterCacheEntry(job.videoUrl, posterUrl);
        job.resolve(posterUrl);
      })
      .catch(() => {
        setPosterCacheEntry(job.videoUrl, null);
        job.resolve(null);
      })
      .finally(() => {
        activePosterExtractions = Math.max(0, activePosterExtractions - 1);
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
  if (!cleanUrl || !videoPosterLruCache.has(cleanUrl)) return undefined;
  const hit = videoPosterLruCache.get(cleanUrl) ?? null;
  videoPosterLruCache.delete(cleanUrl);
  videoPosterLruCache.set(cleanUrl, hit);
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

  const existing = inFlightPosterRequests.get(cleanUrl);
  if (existing) {
    return existing;
  }

  const promise = new Promise<string | null>((resolve) => {
    posterExtractionQueue.push({ videoUrl: cleanUrl, resolve });
    pumpPosterExtractionQueue();
  }).finally(() => {
    inFlightPosterRequests.delete(cleanUrl);
  });

  inFlightPosterRequests.set(cleanUrl, promise);
  return promise;
}
