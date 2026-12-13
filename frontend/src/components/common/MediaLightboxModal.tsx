import { useEffect, useMemo, useRef, useState } from 'react';
import { Music, Play } from 'lucide-react';
import Lightbox, { type Slide, type ZoomRef } from 'yet-another-react-lightbox';
import Thumbnails from 'yet-another-react-lightbox/plugins/thumbnails';
import Video from 'yet-another-react-lightbox/plugins/video';
import Zoom from 'yet-another-react-lightbox/plugins/zoom';
import 'yet-another-react-lightbox/styles.css';
import 'yet-another-react-lightbox/plugins/thumbnails.css';
import { useEscapeLayer } from '@/hooks/useEscapeLayer';
import { useI18n } from '@/lib/i18n';
import { LAYERS } from '@/lib/layers';
import { useAudioPlaybackStore } from '@/store/useAudioPlaybackStore';

export interface MediaLightboxItem {
  id: string;
  url: string;
  modality: 'image' | 'video' | 'audio';
  title?: string;
  metaText?: string;
  mimeType?: string;
}

export interface MediaLightboxModalProps {
  open: boolean;
  index: number;
  items: MediaLightboxItem[];
  onIndexChange?: (index: number) => void;
  onClose: () => void;
}

interface CustomAudioSlide {
  type: 'audio';
  src: string;
  audioId: string;
  audioTitle: string;
  audioMeta?: string;
}

declare module 'yet-another-react-lightbox' {
  interface SlideTypes {
    audio: CustomAudioSlide;
  }
}

export function MediaLightboxModal({
  open,
  index,
  items,
  onIndexChange,
  onClose,
}: MediaLightboxModalProps) {
  const { locale } = useI18n();
  const zoomRef = useRef<ZoomRef>(null);
  const safeIndex = items.length > 0 ? Math.min(Math.max(0, index), items.length - 1) : 0;
  const [activeIndex, setActiveIndex] = useState(safeIndex);
  const [zoomRatio, setZoomRatio] = useState(1);

  useEffect(() => {
    setActiveIndex(safeIndex);
    setZoomRatio(1);
  }, [safeIndex, open]);

  useEscapeLayer(
    open,
    () => {
      onClose();
      return true;
    },
    LAYERS.STUDIO,
  );

  const slides = useMemo<Slide[]>(
    () =>
      items.map((item) => {
        if (item.modality === 'video') {
          const isQuicktime =
            item.mimeType?.toLowerCase() === 'video/quicktime' ||
            /\.mov(?:[?#]|$)/i.test(item.url);
          const videoSource = isQuicktime
            ? ({ src: item.url } as unknown as { src: string; type: string })
            : {
                src: item.url,
                type: item.mimeType || 'video/mp4',
              };
          return {
            type: 'video',
            autoPlay: true,
            controls: true,
            playsInline: true,
            sources: [videoSource],
          };
        }
        if (item.modality === 'audio') {
          return {
            type: 'audio',
            src: item.url,
            audioId: item.id,
            audioTitle: item.title || 'Audio',
            audioMeta: item.metaText,
          };
        }
        return {
          type: 'image',
          src: item.url,
          alt: item.title || '',
        };
      }),
    [items],
  );

  const hasMultiple = items.length > 1;
  const currentItem = items[activeIndex] ?? items[safeIndex] ?? null;
  const currentItemId = currentItem?.id ?? null;
  const currentItemModality = currentItem?.modality ?? null;
  const zoomPercent = Math.round(zoomRatio * 100);

  useEffect(() => {
    if (
      open &&
      currentItemId !== null &&
      (currentItemModality === 'video' || currentItemModality === 'audio')
    ) {
      useAudioPlaybackStore.getState().stop();
    }
  }, [open, currentItemId, currentItemModality]);

  const labels = useMemo(() => {
    if (locale === 'en') {
      return {
        Previous: 'Previous',
        Next: 'Next',
        Close: 'Close (Esc)',
        'Zoom in': 'Zoom in (scroll wheel up)',
        'Zoom out': 'Zoom out (scroll wheel down)',
        'Show thumbnails': 'Show thumbnails',
        'Hide thumbnails': 'Hide thumbnails',
      };
    }
    if (locale === 'zh-TW') {
      return {
        Previous: '上一個',
        Next: '下一個',
        Close: '關閉預覽 (Esc)',
        'Zoom in': '放大（支援滑鼠滾輪縮放）',
        'Zoom out': '縮小（支援滑鼠滾輪縮放）',
        'Show thumbnails': '顯示縮圖列',
        'Hide thumbnails': '隱藏縮圖列',
      };
    }
    return {
      Previous: '上一个',
      Next: '下一个',
      Close: '关闭预览 (Esc)',
      'Zoom in': '放大（支持鼠标滚轮缩放）',
      'Zoom out': '缩小（支持鼠标滚轮缩放）',
      'Show thumbnails': '显示缩略图栏',
      'Hide thumbnails': '隐藏缩略图栏',
    };
  }, [locale]);

  if (!open && items.length === 0) {
    return null;
  }

  return (
    <Lightbox
      open={open && items.length > 0}
      close={onClose}
      index={safeIndex}
      slides={slides}
      plugins={hasMultiple ? [Zoom, Video, Thumbnails] : [Zoom, Video]}
      labels={labels}
      animation={{ fade: 180, swipe: 240, zoom: 200 }}
      carousel={{
        finite: !hasMultiple,
        padding: '48px',
      }}
      controller={{
        closeOnBackdropClick: true,
        closeOnEscape: false,
      }}
      zoom={{
        ref: zoomRef,
        minZoom: 0.2,
        scrollToZoom: true,
        maxZoomPixelRatio: 8,
        zoomInMultiplier: 1.25,
        wheelZoomDistanceFactor: 900,
        doubleClickMaxStops: 2,
        pinchZoomV4: true,
      }}
      thumbnails={{
        position: 'bottom',
        width: 68,
        height: 48,
        border: 1,
        borderRadius: 10,
        padding: 2,
        gap: 10,
        imageFit: 'cover',
        vignette: false,
        showToggle: true,
      }}
      on={{
        view: ({ index: nextIdx }) => {
          setActiveIndex(nextIdx);
          setZoomRatio(1);
          onIndexChange?.(nextIdx);
        },
        zoom: ({ zoom }) => {
          setZoomRatio(zoom);
        },
      }}
      styles={{
        root: {
          '--yarl__portal_zindex': LAYERS.STUDIO,
          '--yarl__color_backdrop': 'rgba(8, 10, 16, 0.82)',
          '--yarl__icon_size': '22px',
          '--yarl__thumbnails_thumbnail_active_border_color': '#9496FD',
          '--yarl__thumbnails_thumbnail_border_color': 'rgba(255, 255, 255, 0.16)',
        },
        container: {
          backdropFilter: 'blur(16px)',
          WebkitBackdropFilter: 'blur(16px)',
        },
        thumbnailsContainer: {
          backgroundColor: 'rgba(8, 10, 16, 0.72)',
          backdropFilter: 'blur(16px)',
          WebkitBackdropFilter: 'blur(16px)',
          borderTop: '1px solid rgba(255, 255, 255, 0.08)',
          paddingTop: '10px',
          paddingBottom: '12px',
        },
        thumbnail: {
          backgroundColor: 'rgba(255, 255, 255, 0.06)',
          overflow: 'hidden',
        },
      }}
      render={{
        buttonPrev: hasMultiple ? undefined : () => null,
        buttonNext: hasMultiple ? undefined : () => null,
        controls: () =>
          currentItem ? (
            <div className="pointer-events-none absolute top-3.5 left-4 z-10 flex max-w-[calc(100vw-180px)] items-center gap-2 rounded-full border border-white/14 bg-black/45 px-3.5 py-1.5 text-[12px] text-white shadow-lg backdrop-blur-md">
              {currentItem.title && (
                <span className="max-w-[200px] truncate font-medium sm:max-w-[380px]">
                  {currentItem.title}
                </span>
              )}
              {currentItem.metaText && (
                <span className="shrink-0 text-white/60 tabular-nums">{currentItem.metaText}</span>
              )}
              {currentItem.modality === 'image' && zoomPercent !== 100 && (
                <button
                  type="button"
                  onClick={() => zoomRef.current?.changeZoom(1)}
                  title={
                    locale === 'en'
                      ? 'Reset zoom to 100%'
                      : locale === 'zh-TW'
                        ? '點擊重置為 100%'
                        : '点击重置为 100%'
                  }
                  className="pointer-events-auto shrink-0 rounded-full bg-white/14 px-2 py-0.5 text-[11px] font-medium text-white/90 tabular-nums transition-colors hover:bg-white/26 cursor-pointer"
                >
                  {zoomPercent}%
                </button>
              )}
              {hasMultiple && (
                <span className="shrink-0 rounded-full bg-white/14 px-2 py-0.5 text-[11px] font-medium tabular-nums">
                  {activeIndex + 1} / {items.length}
                </span>
              )}
            </div>
          ) : null,
        slide: ({ slide }) => {
          if (slide.type === 'audio') {
            return (
              <div
                onClick={(e) => e.stopPropagation()}
                className="flex w-[min(420px,calc(100vw-32px))] flex-col items-center gap-4 rounded-[22px] border border-white/14 bg-[#141722]/92 p-6 text-white shadow-2xl backdrop-blur-xl"
              >
                <div className="flex h-14 w-14 items-center justify-center rounded-[16px] bg-white/10 text-[#9496FD]">
                  <Music className="h-7 w-7" />
                </div>
                <div className="w-full text-center">
                  <div className="truncate text-[14px] font-semibold text-white">
                    {slide.audioTitle}
                  </div>
                  {slide.audioMeta && (
                    <div className="mt-0.5 text-[12px] text-white/55 tabular-nums">
                      {slide.audioMeta}
                    </div>
                  )}
                </div>
                <audio
                  key={slide.audioId}
                  src={slide.src}
                  controls
                  autoPlay
                  onPlay={() => useAudioPlaybackStore.getState().stop()}
                  className="w-full"
                />
              </div>
            );
          }
          return undefined;
        },
        thumbnail: ({ slide }) => {
          if (slide.type === 'video') {
            const videoSrc = slide.sources[0]?.src;
            return (
              <div className="relative h-full w-full overflow-hidden rounded-[8px] bg-black">
                {videoSrc && (
                  <video
                    src={videoSrc}
                    muted
                    playsInline
                    preload="metadata"
                    className="h-full w-full object-cover"
                  />
                )}
                <span className="pointer-events-none absolute inset-0 flex items-center justify-center bg-black/28 text-white">
                  <Play className="h-3.5 w-3.5 fill-current" />
                </span>
              </div>
            );
          }
          if (slide.type === 'audio') {
            return (
              <div className="flex h-full w-full flex-col items-center justify-center gap-0.5 rounded-[8px] bg-white/8 px-1 text-white/85">
                <Music className="h-4 w-4 text-[#9496FD]" />
                <span className="w-full truncate text-center text-[9px] leading-tight">
                  {slide.audioTitle}
                </span>
              </div>
            );
          }
          return undefined;
        },
      }}
    />
  );
}

export default MediaLightboxModal;
