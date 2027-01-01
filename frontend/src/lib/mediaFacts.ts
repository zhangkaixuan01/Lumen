import type { AssetItem, LumenMediaNode, MediaFacts, MediaNodeData, NodeModality, NodeVersionItem } from '@/types/canvas';
import { activeMediaVersion, isUploadedMedia } from './mediaNodeRules';

export type SoundRole = 'voice' | 'sfx' | 'music' | 'unknown';
export const soundNames = { voice: '配音', sfx: '音效', music: '配乐', unknown: '用途未选' };

export function soundRole(value?: unknown): SoundRole {
  switch (String(value ?? '').trim().toLowerCase()) {
    case 'voice': case 'speech': case 'tts': case 'dubbing': case 'vocal': return 'voice';
    case 'music': case 'bgm': case 'instrumental': case 'accompaniment': return 'music';
    case 'sfx': case 'sound_effect': return 'sfx';
    default: return 'unknown';
  }
}

export function mediaSoundRole(data: MediaNodeData): SoundRole {
  const out = data.output;
  const version = activeMediaVersion(out);
  const fact = version?.purpose || out?.purpose || version?.track_type || out?.track_type;
  if (fact) return soundRole(fact);
  // A model's default use is not evidence about an imported file.
  if (isUploadedMedia(data) || out?.operation) return 'unknown';
  return soundRole(data.params?.purpose ?? data.params?.audio_task_type);
}

export function resultSource(data: MediaNodeData) {
  const version = activeMediaVersion(data.output);
  const operation = version?.operation || data.output?.operation;
  const origin = isUploadedMedia(data) ? '本地素材' : version?.model_id || data.output?.model_id;
  const label = operation === 'extend_pause' ? '延长停顿' : operation === 'extract_video_frame' ? '视频取帧' : operation;
  return [origin, label].filter(Boolean).join(' · ') || '来源未记录';
}

export function mediaSeconds(value?: number | null) {
  return value && Number.isFinite(value) && value > 0 ? value.toFixed(2) + 's' : '时长待读取';
}

export function pixelSize(width?: number, height?: number) {
  return width && height && width > 0 && height > 0 ? `${width}×${height}` : '尺寸待读取';
}

export function assetDescription(asset: AssetItem, aliases = 1) {
  const kinds = { upload: '上传文件', snapshot: '节点快照', derived: '处理副本', generated: '生成结果', copy: '素材副本' };
  return [asset.entry_kind ? kinds[asset.entry_kind] : '历史素材',
    asset.entry_kind !== 'upload' && asset.source === 'upload' ? '本地素材' : asset.model_id,
    asset.operation, asset.origin_version ? 'v' + asset.origin_version : '',
    asset.media_type === 'audio' ? soundNames[soundRole(asset.purpose || asset.track_type)] : '',
    asset.width && asset.height ? pixelSize(asset.width, asset.height) : '',
    asset.duration ? mediaSeconds(asset.duration) : '',
    asset.has_audio === false ? '无音轨' : '',
    aliases > 1 ? `同源 ${aliases} 项` : ''].filter(Boolean).join(' · ');
}

export function assetEntries(items: AssetItem[]) {
  const counts = new Map<string, number>();
  for (const item of items) if (item.url) counts.set(item.url, (counts.get(item.url) ?? 0) + 1);
  return counts;
}

export function fromAsset(item: AssetItem): { modality: NodeModality; patch: Partial<MediaNodeData> } {
  const modality = item.media_type === 'video' || item.media_type === 'audio' || item.media_type === 'text'
    ? item.media_type : 'image';
  const upload = item.source === 'upload' || item.entry_kind === 'upload';
  const facts = {
    asset_id: item.id, text: item.text || undefined, url: item.url,
    thumbnail_url: item.thumbnail_url || item.url, mime_type: item.mime_type,
    width: item.width, height: item.height, duration: item.duration, fps: item.fps,
    resolution: item.resolution, has_audio: item.has_audio, purpose: item.purpose,
    track_type: item.track_type, operation: item.operation, origin_version: item.origin_version,
    source: upload ? 'upload' : item.source, model_id: upload ? undefined : item.model_id,
    ...(upload ? { is_uploaded: true } : {}),
  };
  const version: NodeVersionItem = { ...facts, version: 1, prompt: item.prompt || '', created_at: new Date().toISOString() };
  return { modality, patch: {
    title: item.title || '复用素材', prompt: item.prompt || '', executionMode: 'manual',
    params: item.purpose ? { purpose: item.purpose } : {},
    output: { ...facts, active_version: 1, versions: [version] },
  } };
}

export function versionLabel(node: LumenMediaNode) {
  const v = activeMediaVersion(node.data.output)?.version ?? node.data.output?.active_version;
  return node.data.title + (v ? ' · v' + v : '');
}

// Both chat surfaces cache their node catalog while dragging. A version switch
// need not change the URL, the last history item, or even the visible text.
export function composerFactsKey(node: LumenMediaNode) {
  const { output, timelineSpec, params, prompt } = node.data;
  const timeline = timelineSpec ?? params?.timeline_spec;
  const revision = timeline && typeof timeline === 'object' ? (timeline as { revision?: number }).revision : null;
  return JSON.stringify([output?.active_version, output?.active_version_id, activeMediaVersion(output)?.version,
    !!output?.error, output?.width, output?.height, output?.has_audio, output?.duration, !!(output?.transcript || output?.subtitle_srt || output?.text), !!prompt, revision]);
}

export function staleTimelineNotice(item: NodeVersionItem | undefined, draft: unknown) {
  const rendered = item?.rendered_revision;
  if (typeof rendered !== 'number' || !Number.isInteger(rendered) || rendered < 0 ||
    typeof draft !== 'number' || !Number.isInteger(draft) || draft <= 0 || draft === rendered) return '';
  return `预览 r${rendered} · 草稿 r${draft}`;
}

// Read facts only from the version being viewed. Older items may have no receipt.
export function revisionDetails(facts?: MediaFacts) {
  if (!facts) return '';
  const { origin_version: version, pause_edit: gap, frame_sample: frame, frame_request: request } = facts;
  const origin = version ? '源 v' + version + ' · ' : '';
  if (facts.subtitle_position === 'bottom' || facts.subtitle_position === 'top') {
    return origin + (facts.subtitle_position === 'top' ? '顶部字幕' : '底部字幕');
  }
  if (gap && [gap.original_sec, gap.new_sec, gap.delta_sec, gap.at_sec, gap.threshold_db,
    gap.minimum_sec].every(Number.isFinite)) {
    return `${origin}停顿 ${gap.original_sec.toFixed(3)}s → ${gap.new_sec.toFixed(3)}s` +
      `（+${gap.delta_sec.toFixed(3)}s）· ${gap.threshold_db} dB，最短 ${gap.minimum_sec}s · 在 ${gap.at_sec.toFixed(3)}s 试听`;
  }
  if (request?.exact !== true || !['first', 'last', 'before', 'timestamp'].includes(request.which) ||
    !frame || !Number.isInteger(frame.frame_index) || frame.frame_index < 0 ||
    !Number.isSafeInteger(frame.pts) || !Number.isFinite(frame.presentation_sec) || frame.presentation_sec < 0 ||
    typeof frame.time_base !== 'string' || !/^[1-9]\d*([/][1-9]\d*)?$/.test(frame.time_base)) return '';
  const position = request.which === 'first' ? '首帧' : request.which === 'last' ? '尾帧'
    : typeof request.timestamp_sec === 'number' && Number.isFinite(request.timestamp_sec)
      ? request.timestamp_sec + 's' + (request.which === 'before' ? ' 前一帧' : '') : '';
  if (!position) return '';
  return `${origin}请求 ${position} · 第 ${frame.frame_index} 帧（从 0 起）· ${frame.presentation_sec.toFixed(3)}s · PTS ${frame.pts} × ${frame.time_base}`;
}
