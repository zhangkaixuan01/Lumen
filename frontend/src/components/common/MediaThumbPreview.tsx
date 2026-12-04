const VIDEO_EXT_RE = /\.(mp4|mov|webm)(\?|$)/i;

export function MediaThumbPreview({
  url,
  alt = '',
  className,
}: {
  url: string;
  alt?: string;
  className?: string;
}) {
  if (VIDEO_EXT_RE.test(url)) {
    return <video src={url} muted playsInline preload="metadata" className={className} />;
  }
  return <img src={url} alt={alt} draggable={false} className={className} />;
}
