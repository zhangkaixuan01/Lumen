import { useModalFocus } from '@/hooks/useDialogFocus';
import { useCallback, useEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { RotateCcw, X, ZoomIn, ZoomOut } from 'lucide-react';
import { Button, IconButton } from '@/components/ui';
import { useEscapeLayer } from '@/hooks/useEscapeLayer';
import { LAYERS } from '@/lib/layers';
import { useRuntimeStore } from '@/store/useRuntimeStore';

/* ==========================================================================
   Section 1: 个人资料 & 头像裁剪上传
   ========================================================================== */
export const MAX_AVATAR_FILE_BYTES = 10 * 1024 * 1024; // 10 MB
const CROP_VIEW_SIZE = 232;
const CROP_OUTPUT_SIZE = 512;

export interface AvatarCropSource {
  file: File;
  objectUrl: string;
  naturalW: number;
  naturalH: number;
}

function clampAvatarOffset(
  offset: { x: number; y: number },
  naturalW: number,
  naturalH: number,
  zoom: number,
): { x: number; y: number } {
  const baseScale = CROP_VIEW_SIZE / Math.max(1, Math.min(naturalW, naturalH));
  const dispW = naturalW * baseScale * zoom;
  const dispH = naturalH * baseScale * zoom;
  const maxX = Math.max(0, (dispW - CROP_VIEW_SIZE) / 2);
  const maxY = Math.max(0, (dispH - CROP_VIEW_SIZE) / 2);
  return {
    x: Math.min(maxX, Math.max(-maxX, offset.x)),
    y: Math.min(maxY, Math.max(-maxY, offset.y)),
  };
}

export function AvatarCropModal({
  source,
  saving,
  onCancel,
  onConfirm,
}: {
  source: AvatarCropSource;
  saving: boolean;
  onCancel: () => void;
  onConfirm: (blob: File | Blob, filename: string) => Promise<void>;
}) {
  const [zoom, setZoom] = useState(1);
  const [offset, setOffset] = useState<{ x: number; y: number }>({ x: 0, y: 0 });
  const cropViewportRef = useRef<HTMLDivElement | null>(null);
  const zoomRef = useRef(zoom);
  zoomRef.current = zoom;
  const imgRef = useRef<HTMLImageElement | null>(null);
  const dragStateRef = useRef<{
    pointerId: number;
    startX: number;
    startY: number;
    originX: number;
    originY: number;
  } | null>(null);

  const modal = useModalFocus(true);
  useEscapeLayer(
    true,
    () => {
      if (!saving) onCancel();
      return true;
    },
    LAYERS.SETTINGS + 2,
  );

  const baseScale = CROP_VIEW_SIZE / Math.max(1, Math.min(source.naturalW, source.naturalH));
  const dispW = source.naturalW * baseScale * zoom;
  const dispH = source.naturalH * baseScale * zoom;
  const imgLeft = (CROP_VIEW_SIZE - dispW) / 2 + offset.x;
  const imgTop = (CROP_VIEW_SIZE - dispH) / 2 + offset.y;

  const applyZoom = useCallback(
    (nextZoomRaw: number) => {
      const nextZoom = Math.min(3, Math.max(1, Number(nextZoomRaw.toFixed(3))));
      setZoom(nextZoom);
      setOffset((prev) => clampAvatarOffset(prev, source.naturalW, source.naturalH, nextZoom));
    },
    [source.naturalH, source.naturalW],
  );

  useEffect(() => {
    const el = cropViewportRef.current;
    if (!el) return;
    const handleWheel = (e: WheelEvent) => {
      e.preventDefault();
      const delta = e.deltaY < 0 ? 0.08 : -0.08;
      applyZoom(zoomRef.current + delta);
    };
    el.addEventListener('wheel', handleWheel, { passive: false });
    return () => {
      el.removeEventListener('wheel', handleWheel);
    };
  }, [applyZoom]);

  const handleConfirmCrop = async () => {
    if (saving) return;
    const isUntouchedSquareGif =
      source.file.type === 'image/gif' &&
      zoom === 1 &&
      Math.abs(offset.x) < 0.5 &&
      Math.abs(offset.y) < 0.5 &&
      source.naturalW / Math.max(1, source.naturalH) >= 0.9 &&
      source.naturalW / Math.max(1, source.naturalH) <= 1.11;

    if (isUntouchedSquareGif) {
      await onConfirm(source.file, source.file.name || 'avatar.gif');
      return;
    }

    const imgEl = imgRef.current;
    if (!imgEl) return;

    const canvas = document.createElement('canvas');
    canvas.width = CROP_OUTPUT_SIZE;
    canvas.height = CROP_OUTPUT_SIZE;
    const ctx = canvas.getContext('2d');
    if (!ctx) return;

    const ratio = CROP_OUTPUT_SIZE / CROP_VIEW_SIZE;
    ctx.clearRect(0, 0, CROP_OUTPUT_SIZE, CROP_OUTPUT_SIZE);
    ctx.imageSmoothingEnabled = true;
    ctx.imageSmoothingQuality = 'high';
    ctx.drawImage(imgEl, imgLeft * ratio, imgTop * ratio, dispW * ratio, dispH * ratio);

    const exportBlob = await new Promise<Blob | null>((resolve) => {
      canvas.toBlob((b) => resolve(b), 'image/webp', 0.92);
    });
    if (exportBlob && exportBlob.type === 'image/webp') {
      await onConfirm(exportBlob, 'avatar.webp');
      return;
    }
    const pngBlob = await new Promise<Blob | null>((resolve) => {
      canvas.toBlob((b) => resolve(b), 'image/png');
    });
    if (!pngBlob) {
      useRuntimeStore.getState().showToast('裁剪头像失败，请重试', 'warning');
      return;
    }
    await onConfirm(pngBlob, 'avatar.png');
  };

  if (typeof document === 'undefined') return null;

  return createPortal(
    <div
      {...modal}
      role="dialog"
      aria-modal="true"
      aria-label="调整头像"
      style={{ zIndex: LAYERS.SETTINGS + 2 }}
      onClick={(e) => {
        e.stopPropagation();
        if (!saving && e.target === e.currentTarget) onCancel();
      }}
      className="fixed inset-0 flex items-center justify-center bg-scrim p-4 backdrop-blur-[6px]"
    >
      <div
        onClick={(e) => e.stopPropagation()}
        className="w-[min(380px,calc(100vw-32px))] rounded-[22px] border border-line-strong/80 bg-elevated/98 p-6 text-fg shadow-lm-lg backdrop-blur-2xl"
      >
        <div className="flex items-center justify-between gap-3">
          <h3 className="text-[15px] leading-6 font-semibold text-fg">调整头像</h3>
          <IconButton
            size="sm"
            disabled={saving}
            onClick={onCancel}
            aria-label="关闭头像裁剪"
            className="-mr-1.5 shrink-0"
          >
            <X className="h-4 w-4" />
          </IconButton>
        </div>

        {/* Circular Interactive Crop Viewport */}
        <div className="my-5 flex flex-col items-center">
          <div
            ref={cropViewportRef}
            style={{ width: CROP_VIEW_SIZE, height: CROP_VIEW_SIZE }}
            onPointerDown={(e) => {
              if (saving) return;
              e.preventDefault();
              e.currentTarget.setPointerCapture(e.pointerId);
              dragStateRef.current = {
                pointerId: e.pointerId,
                startX: e.clientX,
                startY: e.clientY,
                originX: offset.x,
                originY: offset.y,
              };
            }}
            onPointerMove={(e) => {
              const st = dragStateRef.current;
              if (!st || st.pointerId !== e.pointerId) return;
              const next = clampAvatarOffset(
                {
                  x: st.originX + (e.clientX - st.startX),
                  y: st.originY + (e.clientY - st.startY),
                },
                source.naturalW,
                source.naturalH,
                zoom,
              );
              setOffset(next);
            }}
            onPointerUp={(e) => {
              if (dragStateRef.current?.pointerId === e.pointerId) {
                dragStateRef.current = null;
              }
            }}
            onPointerCancel={() => {
              dragStateRef.current = null;
            }}
            className="relative overflow-hidden rounded-full border-2 border-line-strong/80 bg-control shadow-lm-md touch-none select-none cursor-grab active:cursor-grabbing"
          >
            <img
              ref={imgRef}
              src={source.objectUrl}
              alt="头像预览"
              draggable={false}
              style={{
                width: dispW,
                height: dispH,
                left: imgLeft,
                top: imgTop,
              }}
              className="pointer-events-none absolute max-w-none select-none"
            />
            <div className="pointer-events-none absolute inset-0 rounded-full ring-1 ring-inset ring-white/20" />
          </div>

          {/* Zoom Controls */}
          <div className="mt-4 flex w-full max-w-[252px] items-center gap-2.5">
            <button
              type="button"
              disabled={zoom <= 1 || saving}
              onClick={() => applyZoom(zoom - 0.15)}
              aria-label="缩小"
              className="inline-flex h-7 w-7 shrink-0 items-center justify-center rounded-full text-fg-muted transition-colors hover:bg-hover hover:text-fg disabled:opacity-40 cursor-pointer"
            >
              <ZoomOut className="h-3.5 w-3.5" />
            </button>
            <input
              type="range"
              min={1}
              max={3}
              step={0.01}
              value={zoom}
              disabled={saving}
              onChange={(e) => applyZoom(Number(e.target.value))}
              aria-label="头像缩放比例"
              className="h-1.5 flex-1 accent-[var(--lm-cta)] cursor-pointer"
            />
            <button
              type="button"
              disabled={zoom >= 3 || saving}
              onClick={() => applyZoom(zoom + 0.15)}
              aria-label="放大"
              className="inline-flex h-7 w-7 shrink-0 items-center justify-center rounded-full text-fg-muted transition-colors hover:bg-hover hover:text-fg disabled:opacity-40 cursor-pointer"
            >
              <ZoomIn className="h-3.5 w-3.5" />
            </button>
            {(zoom > 1.001 || Math.abs(offset.x) > 0.5 || Math.abs(offset.y) > 0.5) && (
              <button
                type="button"
                disabled={saving}
                onClick={() => {
                  setZoom(1);
                  setOffset({ x: 0, y: 0 });
                }}
                title="重置位置与缩放"
                className="inline-flex h-7 w-7 shrink-0 items-center justify-center rounded-full text-fg-faint transition-colors hover:bg-hover hover:text-fg cursor-pointer"
              >
                <RotateCcw className="h-3.5 w-3.5" />
              </button>
            )}
          </div>
        </div>

        <div className="flex items-center justify-end gap-2">
          <Button variant="ghost" size="md" disabled={saving} onClick={onCancel}>
            取消
          </Button>
          <Button
            variant="primary"
            size="md"
            loading={saving}
            onClick={() => void handleConfirmCrop()}
          >
            保存头像
          </Button>
        </div>
      </div>
    </div>,
    document.body,
  );
}
