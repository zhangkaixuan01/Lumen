import type { LumenNode, MediaNodeData, NodeVersionItem } from '@/types/canvas';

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

export function versionSource(item?: NodeVersionItem) {
  if (!item) return;
  if (item.source === 'upload' || item.source === 'generated') return item.source;
  if (typeof item.is_uploaded === 'boolean') return item.is_uploaded ? 'upload' : 'generated';
  // Legacy imported revisions sometimes only have the original file label.
  if (/^(本地上传|拖入上传|粘贴上传|上传素材|本地导入)\s*[:：]/.test(item.prompt ?? '')) return 'upload';
  if (item.generation_provider || item.model_id || item.vendor_task_id) return 'generated';
}

export function isUploadedMedia(data: MediaNodeData) {
  const current = versionSource(activeMediaVersion(data.output));
  if (current) return current === 'upload';
  if (data.output?.source) return data.output.source === 'upload';
  return data.output?.is_uploaded ?? Boolean(data.params?.is_uploaded || data.params?.source === 'upload');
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
    curVersions.some((v) => versionSource(v) !== 'upload');
  return { curVersions, prevCount, nextVer, hasPriorGeneratedVersions };
}

// Match canvas_elements._MAX_NODE_VERSIONS even if a delete or another
// import is queued before the server returns the authoritative history.
const maxVersions = 20;
export function appendedUploadHistory(
  previous: MediaNodeData['output'],
  { curVersions, prevCount, nextVer }: ReturnType<typeof uploadVersionInfo>,
  item: NodeVersionItem,
) {
  return {
    ...(previous?.versions_trimmed ? { versions_trimmed: true } : {}),
    active_version: nextVer,
    active_version_id: null,
    versions: [...curVersions, { ...item, version: nextVer }].slice(-maxVersions),
    versions_count: Math.min(maxVersions, Math.max(prevCount, curVersions.length) + 1),
    versions_max_version: nextVer,
  };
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
  const params = { ...live.params };
  if (live.modality === 'video') delete params.draft_task_id;
  return {
    ...(rename ? { title: filename.slice(0, 32) } : {}),
    ...(!hasPriorGeneratedVersions && live.model === initial.model ? { model: undefined } : {}),
    params: {
      ...params,
      is_uploaded: true,
      source: 'upload',
      ...(ratio && !keepRatio ? { ratio } : {}),
    },
  };
}

// A trimmed list may not contain the active item. Never substitute a different
// version's paid task just because it is the last item in the list.
export function activeMediaVersion(output: MediaNodeData['output']) {
  const versions = output?.versions ?? [];
  if (output?.active_version_id) {
    const match = versions.find(v => v.id === output.active_version_id);
    if (match && (output.active_version == null || match.version === output.active_version)) return match;
  }
  if (output?.active_version != null) {
    return versions.find(v => v.version === output.active_version &&
      (!output.active_version_id || !v.id || v.id === output.active_version_id));
  }
  return output?.active_version_id ? undefined : versions.at(-1);
}

export function videoDraftSource(output: MediaNodeData['output']) {
  const item = activeMediaVersion(output);
  // Older in-place edits could leave the previous draft ID and paid task
  // on the node. Never mix draft metadata from different versions.
  const conflict = output?.active_version != null && output.versions?.some(v =>
    v.version === output.active_version || (output.active_version_id && v.id === output.active_version_id));
  const source = item ?? (conflict ? undefined : output);
  return {
    version: output?.active_version ?? item?.version,
    id: item ? item.id : output?.active_version_id,
    url: output?.url ?? item?.url,
    model: source?.model_id,
    task: String(source?.vendor_task_id ?? '').trim(),
    draft: Boolean(source?.is_draft),
  };
}

// Project a snapshot without spreading the previous media into it. Preview,
// optimistic selection and split all agree on which file the user is seeing.
export function versionOutput(item: NodeVersionItem, history?: MediaNodeData['output']): NonNullable<MediaNodeData['output']> {
  const source = versionSource(item);
  const metadata: Record<string, unknown> = {};
  for (const key of [
    'text', 'prompt', 'url', 'thumbnail_url', 'object_key', 'mime_type', 'asset_id', 'size_bytes',
    'first_frame_url', 'storage_provider', 'voice_clone_id', 'subtitle', 'subtitle_srt_url',
    'subtitle_source_srt_url', 'subtitle_error', 'audio_clip_processed', 'transcript_reference', 'web_search_calls',
    'layers_manifest', 'z_index', 'layer_name', 'layer_description', 'bounding_box', 'text_recognition',
    'model_id', 'generation_provider', 'vendor_task_id', 'track_type', 'track_description',
    'dubbed_video_url', 'output_format', 'seed', 'last_frame_url', 'transcript',
    'subtitle_srt', 'subtitle_source_srt', 'subtitle_text', 'duration', 'ratio',
    'image_revision', 'frame_request', 'frame_sample', 'pause_edit',
    'resolution', 'width', 'height', 'fps', 'purpose', 'has_audio', 'operation', 'origin_node_id', 'origin_version', 'extra_image_urls', 'is_draft', 'reasoning',
  ]) {
    if (Object.hasOwn(item, key)) metadata[key] = (item as unknown as Record<string, unknown>)[key];
  }
  return {
    ...metadata,
    ...(source ? { source, is_uploaded: source === 'upload' } : {}),
    ...(history?.versions_trimmed ? { versions_trimmed: true } : {}),
    ...(history?.versions_count != null ? { versions_count: history.versions_count } : {}),
    ...(history?.versions_max_version != null ? { versions_max_version: history.versions_max_version } : {}),
    active_version: item.version,
    active_version_id: item.id || null,
    versions: history?.versions ?? [item],
  };
}
