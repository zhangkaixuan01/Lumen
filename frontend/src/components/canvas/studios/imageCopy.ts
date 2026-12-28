import { buildUploadedNodeOutput, type UploadedAssetResponse } from '@/api/library';
import type { LumenMediaNode, LumenNode } from '@/types/canvas';
import { placeUploadedNode } from '@/lib/viewportGeometry';

export function placeImageCopy(
  nodes: LumenNode[], source: LumenMediaNode, base: { x: number; y: number },
  file: File, upload: UploadedAssetResponse, width: number, height: number, ratio: string | null,
  title: string, prompt: string, operation: string,
) {
  const output = buildUploadedNodeOutput({ ...upload, width, height }, { file, prompt });
  const origin = { operation, origin_node_id: source.id,
    origin_version: source.data.output?.active_version, ...(ratio ? { ratio } : {}) };
  return placeUploadedNode(base, nodes, 'image', {
    title, prompt, executionMode: 'manual',
    params: { is_uploaded: true, source: source.data.modality === 'video' ? 'video_frame' : 'upload',
      ...(ratio ? { ratio } : {}) },
    output: { ...output, ...origin, versions: [{ ...output.versions[0], ...origin }] },
  });
}
