import { useState } from 'react';
import type { NodeModality } from '@/types/canvas';
import { getModalityIcon } from './chatHelpers';

// Only reuse still images. A video without a poster must not start a media request.
export function targetPreview(modality: NodeModality, output?: { thumbnail_url?: string | null; url?: string | null } | null) {
  if (modality === 'image') return output?.thumbnail_url || output?.url || undefined;
  if (modality === 'video' && output?.thumbnail_url && output.thumbnail_url !== output.url) {
    return output.thumbnail_url;
  }
}

export function TargetThumbnail({ modality, src }: { modality: NodeModality; src?: string }) {
  const [failed, setFailed] = useState<string>();
  const Icon = getModalityIcon(modality);
  return (
    <span aria-hidden className="flex size-[30px] shrink-0 items-center justify-center overflow-hidden rounded-[8px] bg-control text-fg-muted">
      {src && src !== failed
        ? <img src={src} alt="" loading="lazy" onError={() => setFailed(src)} className="size-full object-cover" />
        : <Icon className="size-[16px]" strokeWidth={1.75} />}
    </span>
  );
}
