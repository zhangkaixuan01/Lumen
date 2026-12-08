import { useEffect, useState } from 'react';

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

  useEffect(() => {
    setPosterFailed(false);
  }, [poster, url]);

  const isVideo = modality === 'video' || VIDEO_EXT_RE.test(url);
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

  return <img src={url} alt={alt} draggable={false} className={className} />;
}
