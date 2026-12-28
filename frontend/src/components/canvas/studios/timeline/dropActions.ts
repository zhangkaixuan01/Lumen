import { shortcut } from '@/lib/canvasShortcuts';
/**
 * Media-bin item → timeline edit (shared by click-to-add at playhead and drag & drop onto tracks).
 */
import type { LumenMediaNode } from '@/types/canvas';
import { getTextNodeBody } from './canvasMedia';
import {
  type ActionResult,
  addSfxAt,
  addVideoClip,
  addVoiceAt,
  setBgmFromBuiltin,
  setBgmFromNode,
} from './timelineActions';
import type { TimelineDragPayload } from './TimelineStudioContext';
import {
  clamp,
  collectAllIds,
  computeTimelineLayout,
  cuesFromTextNodeBody,
  findClipIndexAt,
  genId,
} from './timelineMath';
import {
  TIMELINE_LIMITS,
  type TimelineMediaInfo,
  type TimelineSpec,
  type TimelineTrackId,
  type TimelineVideoClip,
} from './types';

export type StudioDragPayload = TimelineDragPayload | { kind: 'canvas_image'; nodeId: string };

export interface DropEnv {
  resolveMedia: (nodeId: string) => TimelineMediaInfo | null;
  textNodes: LumenMediaNode[];
}

export function buildDropAction(
  payload: StudioDragPayload,
  at: number,
  env: DropEnv,
  target?: { track?: TimelineTrackId; lane?: number; insertIndex?: number },
): (spec: TimelineSpec) => ActionResult {
  return (spec) => {
    const layout = computeTimelineLayout(spec);
    switch (payload.kind) {
      case 'canvas_image':
      case 'canvas_video': {
        const info = env.resolveMedia(payload.nodeId);
        const isImage = payload.kind === 'canvas_image' || info?.modality === 'image';
        if (!info || !info.url) {
          return { error: isImage ? '该图片节点暂无可用素材' : '该视频节点暂无可用素材' };
        }
        let idx = target?.insertIndex;
        if (idx === undefined) {
          if (layout.clips.length === 0) idx = 0;
          else {
            const ci = findClipIndexAt(layout, at);
            const lay = layout.clips[Math.max(0, ci)];
            idx = at > (lay.start_sec + lay.end_sec) / 2 ? lay.index + 1 : lay.index;
          }
        }
        if (isImage) {
          if (spec.video_clips.length >= TIMELINE_LIMITS.MAX_VIDEO_CLIPS) {
            return { error: `画面片段最多 ${TIMELINE_LIMITS.MAX_VIDEO_CLIPS} 段` };
          }
          const id = genId('v', collectAllIds(spec));
          const clip: TimelineVideoClip = {
            clip_id: id,
            node_id: info.nodeId,
            media_type: 'image',
            motion: 'ken_burns_in',
            source_version: info.activeVersion,
            source_duration_sec: null,
            title: info.title || `画面 ${spec.video_clips.length + 1}`,
            in_sec: 0,
            out_sec: TIMELINE_LIMITS.IMAGE_DEFAULT_SEC,
            speed: 1,
            hold_sec: 0,
            volume_db: 0,
            muted: true,
            transition_in: { type: 'none', duration_sec: 0 },
          };
          const list = [...spec.video_clips];
          list.splice(clamp(idx, 0, list.length), 0, clip);
          return { spec: { ...spec, video_clips: list }, select: { kind: 'video', id } };
        }
        return addVideoClip(spec, info, idx);
      }
      case 'canvas_audio': {
        if (payload.role === 'unknown' && !['A1', 'A2', 'A3'].includes(target?.track ?? '')) return { error: '请选择配音、音效或配乐轨道' };
        const info = env.resolveMedia(payload.nodeId);
        if (!info || !info.url) return { error: '该音频节点暂无可用素材' };
        const track =
          target?.track ?? (payload.role === 'music' ? 'A3' : payload.role === 'sfx' ? 'A2' : 'A1');
        if (track === 'A3') return setBgmFromNode(spec, info);
        if (track === 'A2') return addSfxAt(spec, layout, { node: info }, at, target?.lane);
        return addVoiceAt(spec, layout, info, at);
      }
      case 'builtin_sfx': {
        if (target?.track === 'A3') return setBgmFromBuiltin(spec, payload.item);
        return addSfxAt(spec, layout, { builtin: payload.item }, at, target?.lane);
      }
      case 'text_node': {
        const node = env.textNodes.find((n) => n.id === payload.nodeId);
        if (!node) return { error: '找不到该文本节点' };
        if (layout.clips.length === 0) return { error: '请先添加视频镜头再导入字幕' };
        const body = getTextNodeBody(node);
        let confirmation: string | undefined;
        const cues = cuesFromTextNodeBody(body, layout, collectAllIds(spec), notice => { confirmation = notice; });
        if (cues.length === 0) return { error: '未能从该文本解析出字幕（支持 SRT 或逐行台词）' };
        return {
          spec: {
            ...spec,
            subtitle: {
              enabled: true,
              source_node_id: node.id,
              style_preset: spec.subtitle?.style_preset ?? 'cinema_clean',
              cues,
            },
          },
          confirmation,
          select: { kind: 'cue', id: cues[0].id },
          message: `已导入 ${cues.length} 条字幕${shortcut('（可 Ctrl+Z 撤销）')}`,
        };
      }
      default:
        return { error: '不支持的素材类型' };
    }
  };
}
