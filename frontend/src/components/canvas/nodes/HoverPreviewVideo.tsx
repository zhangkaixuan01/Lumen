import { useEffect, useRef } from 'react';

/**
 * Ephemeral hover-preview `<video>` mounted ONLY while the user hovers a VideoMediaNode card
 * (`FE-C-P0-4`). Immediately tears down `src` + `load()` on unmount so idle video cards hold
 * zero Chromium `WebMediaPlayer` decoders in GPU/system memory.
 */
export function HoverPreviewVideo({
  src,
  poster,
  onMeta,
}: {
  src: string;
  poster?: string;
  onMeta: (duration: number, videoWidth: number, videoHeight: number) => void;
}) {
  const videoRef = useRef<HTMLVideoElement | null>(null);

  useEffect(() => {
    const el = videoRef.current;
    if (!el) return;
    if (el.getAttribute('src') !== src) {
      el.src = src;
    }
    void el.play().catch(() => {});
    return () => {
      try {
        el.pause();
        el.removeAttribute('src');
        el.load();
      } catch {
        // ignore decoder teardown errors
      }
    };
  }, [src]);

  return (
    <video
      ref={videoRef}
      poster={poster}
      preload="metadata"
      autoPlay
      muted
      loop
      playsInline
      onLoadedMetadata={(e) => {
        onMeta(
          e.currentTarget.duration,
          e.currentTarget.videoWidth,
          e.currentTarget.videoHeight,
        );
      }}
      className="absolute inset-0 h-full w-full object-cover select-none"
    />
  );
}
