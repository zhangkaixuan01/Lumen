import type { LumenNode, MediaNodeData } from '@/types/canvas';

export function isEligibleMediaDrag(dt: DataTransfer, kind: 'image' | 'video' | 'audio'): boolean {
  if (!dt.types.includes('Files')) return false;
  const mime = dt.items?.[0]?.type;
  // Browsers may hide the type while hovering. The drop handler validates the file.
  return !mime || mime.toLowerCase().startsWith(kind + '/');
}

export function canEditMediaNode(canEditCanvas: boolean, locked?: boolean, lockedByAgent?: boolean) {
  return canEditCanvas && !locked && !lockedByAgent;
}

export function findUploadTarget(
  origin: { canvasId: string; generation: number; nodeId: string },
  current: { activeCanvasId: string; nodes: LumenNode[] },
  generation: number,
) {
  if (origin.generation !== generation || origin.canvasId !== current.activeCanvasId) return;
  const target = current.nodes.find((n) => n.id === origin.nodeId);
  return target?.type === 'mediaNode' ? target : undefined;
}

export function uploadVersionInfo(curOutput: MediaNodeData['output'], fallback: MediaNodeData['output']) {
  const curVersions = curOutput?.versions ?? fallback?.versions ?? [];
  const prevCount = curOutput?.versions_count ?? 0;
  // A truncated list may omit the highest version or a previously generated result.
  const nextVer = 1 + Math.max(
    curOutput?.versions_max_version ?? 0,
    prevCount,
    curOutput?.active_version ?? 0,
    ...curVersions.map((v) => v.version ?? 0),
    curVersions.length,
  );
  const hasPriorGeneratedVersions =
    prevCount > curVersions.length ||
    curVersions.some((v) => !v.prompt || !/^(本地上传|拖入上传|粘贴上传|上传素材)\s*[:：]/.test(v.prompt));
  return { curVersions, prevCount, nextVer, hasPriorGeneratedVersions };
}

const defaultUploadTitles: Record<string, string[]> = {
  image: ['Image', '图像'],
  video: ['Video', '视频'],
  audio: ['Audio', '音频'],
};

export function uploadNodeFields(
  initial: MediaNodeData,
  live: MediaNodeData,
  filename: string,
  hasPriorGeneratedVersions: boolean,
  ratio?: string,
): Partial<MediaNodeData> {
  const rename = initial.title === live.title &&
    (!live.title || defaultUploadTitles[live.modality]?.includes(live.title));
  const keepRatio = live.params?.ratio !== initial.params?.ratio;
  return {
    ...(rename ? { title: filename.slice(0, 32) } : {}),
    ...(!hasPriorGeneratedVersions && live.model === initial.model ? { model: undefined } : {}),
    params: {
      ...live.params,
      is_uploaded: true,
      source: 'upload',
      ...(ratio && !keepRatio ? { ratio } : {}),
    },
  };
}
