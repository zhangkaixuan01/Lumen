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
import { collectAllIds, computeTimelineLayout, cuesFromTextNodeBody, findClipIndexAt } from './timelineMath';
import type { TimelineMediaInfo, TimelineSpec, TimelineTrackId } from './types';

export interface DropEnv {
  resolveMedia: (nodeId: string) => TimelineMediaInfo | null;
  textNodes: LumenMediaNode[];
}

export function buildDropAction(
  payload: TimelineDragPayload,
  at: number,
  env: DropEnv,
  target?: { track?: TimelineTrackId; lane?: number; insertIndex?: number },
): (spec: TimelineSpec) => ActionResult {
  return (spec) => {
    const layout = computeTimelineLayout(spec);
    switch (payload.kind) {
      case 'canvas_video': {
        const info = env.resolveMedia(payload.nodeId);
        if (!info || !info.url) return { error: '该视频节点暂无可用素材' };
        let idx = target?.insertIndex;
        if (idx === undefined) {
          if (layout.clips.length === 0) idx = 0;
          else {
            const ci = findClipIndexAt(layout, at);
            const lay = layout.clips[Math.max(0, ci)];
            idx = at > (lay.start_sec + lay.end_sec) / 2 ? lay.index + 1 : lay.index;
          }
        }
        return addVideoClip(spec, info, idx);
      }
      case 'canvas_audio': {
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
        const cues = cuesFromTextNodeBody(body, layout, collectAllIds(spec));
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
          select: { kind: 'cue', id: cues[0].id },
          message: `已导入 ${cues.length} 条字幕（可 Ctrl+Z 撤销）`,
        };
      }
      default:
        return { error: '不支持的素材类型' };
    }
  };
}
