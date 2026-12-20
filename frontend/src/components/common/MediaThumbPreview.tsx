import { useEffect, useState } from 'react';
import { Image as ImageIcon } from 'lucide-react';

const VIDEO_EXT_RE = /\.(mp4|mov|webm|m4v)(\?|$)/i;

export function MediaThumbPreview({
  url,
  alt = '',
  className,
  modality,
  poster,
}: {
  url: string;
  alt?: string;
  className?: string;
  modality?: string;
  poster?: string;
}) {
  const [posterFailed, setPosterFailed] = useState(false);
  const [imgFailed, setImgFailed] = useState(false);

  useEffect(() => {
    setPosterFailed(false);
  }, [poster, url]);

  useEffect(() => {
    setImgFailed(false);
  }, [url]);

  const isVideo = modality === 'video' || (Boolean(url) && VIDEO_EXT_RE.test(url));
  const hasDistinctPoster = Boolean(
    poster && poster !== url && !VIDEO_EXT_RE.test(poster) && !posterFailed,
  );

  if (isVideo) {
    if (hasDistinctPoster && poster) {
      return (
        <img
          src={poster}
          alt={alt}
          draggable={false}
          onError={() => setPosterFailed(true)}
          className={className}
        />
      );
    }
    return <video src={url} muted playsInline preload="metadata" className={className} />;
  }

  if (!url || imgFailed) {
    return (
      <div
        role="img"
        aria-label={alt || '图像缩略图'}
        className={`flex items-center justify-center bg-control/60 text-fg-faint ${className ?? ''}`}
      >
        <ImageIcon className="h-4 w-4 shrink-0 text-fg-faint" />
      </div>
    );
  }

  return (
    <img
      src={url}
      alt={alt}
      draggable={false}
      onError={() => setImgFailed(true)}
      className={className}
    />
  );
}
