import { useMemo } from 'react';
import { useStore } from '@xyflow/react';
import {
  AlignLeft,
  AudioLines,
  FileText,
  Image as ImageIcon,
  Music,
  SquarePlay,
  Video,
} from 'lucide-react';
import { useVoiceAsr } from '@/components/chat/useVoiceAsr';
import { useCanvasStore } from '@/store/useCanvasStore';
import type { NodeModality, PinColor } from '@/types/canvas';

export const PIN_SWATCHES: { color: Exclude<PinColor, null>; cls: string; label: string }[] = [
  { color: 'emerald', cls: 'bg-emerald-500', label: '已确认' },
  { color: 'amber', cls: 'bg-amber-500', label: '待确认' },
  { color: 'blue', cls: 'bg-blue-500', label: '参考' },
  { color: 'purple', cls: 'bg-purple-500', label: '精选' },
  { color: 'rose', cls: 'bg-rose-500', label: '需修改' },
];

export const MODALITY_ICONS: Record<NodeModality, typeof ImageIcon> = {
  text: FileText,
  image: ImageIcon,
  video: Video,
  audio: Music,
};

export const MODALITY_DOT_COLORS: Record<NodeModality, string> = {
  text: 'var(--lm-mod-text)',
  image: 'var(--lm-mod-image)',
  video: 'var(--lm-mod-video)',
  audio: 'var(--lm-mod-audio)',
};

export interface BranchMenuItem {
  modality: NodeModality;
  title: string;
  desc: string;
  Icon: typeof AlignLeft;
}

export const IMAGE_LEFT_CONTEXT_ITEMS: BranchMenuItem[] = [
  {
    modality: 'text',
    title: '文本参考',
    desc: '分镜脚本、设定文档或文案',
    Icon: AlignLeft,
  },
  {
    modality: 'image',
    title: '图片参考',
    desc: '角色造型、构图与画风参考',
    Icon: ImageIcon,
  },
];

export const TEXT_IMAGE_LEFT_CONTEXT_ITEMS = IMAGE_LEFT_CONTEXT_ITEMS;

export const TEXT_LEFT_CONTEXT_ITEMS: BranchMenuItem[] = [
  ...IMAGE_LEFT_CONTEXT_ITEMS,
  {
    modality: 'video',
    title: '视频参考',
    desc: '视频内容理解与分镜拆解',
    Icon: SquarePlay,
  },
  {
    modality: 'audio',
    title: '音频参考',
    desc: '语音/配乐理解与台词提炼',
    Icon: AudioLines,
  },
];

export const VIDEO_SEEDANCE20_LEFT_CONTEXT_ITEMS: BranchMenuItem[] = [
  {
    modality: 'text',
    title: '文本参考',
    desc: '镜头调度描述与台词脚本',
    Icon: AlignLeft,
  },
  {
    modality: 'image',
    title: '图片参考',
    desc: '首尾关键帧或全模态参考图（最多 9 张）',
    Icon: ImageIcon,
  },
  {
    modality: 'video',
    title: '视频参考',
    desc: '运镜参考、视频编辑或延长（最多 3 段）',
    Icon: SquarePlay,
  },
  {
    modality: 'audio',
    title: '音频参考',
    desc: '配乐节拍或对白驱动（需配合图/视，最多 3 段）',
    Icon: AudioLines,
  },
];

export const VIDEO_LEFT_CONTEXT_ITEMS: BranchMenuItem[] = [
  {
    modality: 'text',
    title: '文本参考',
    desc: '镜头调度描述与台词脚本',
    Icon: AlignLeft,
  },
  {
    modality: 'image',
    title: '图片参考',
    desc: '首尾关键帧或视觉风格参考',
    Icon: ImageIcon,
  },
  {
    modality: 'video',
    title: '视频参考',
    desc: '运镜节奏、续拍与局部重制',
    Icon: SquarePlay,
  },
  {
    modality: 'audio',
    title: '音频参考',
    desc: '配乐节拍、旁白或环境音效',
    Icon: AudioLines,
  },
];

export const AUDIO_LEFT_CONTEXT_ITEMS: BranchMenuItem[] = [
  {
    modality: 'text',
    title: '文本参考',
    desc: '旁白台词、歌词或声音描述',
    Icon: AlignLeft,
  },
];

export const AUDIO_MUSIC_LEFT_CONTEXT_ITEMS: BranchMenuItem[] = [
  ...AUDIO_LEFT_CONTEXT_ITEMS,
  {
    modality: 'image',
    title: '看图配乐参考',
    desc: '依据画面光影与情绪生成配乐',
    Icon: ImageIcon,
  },
];

export const AUDIO_VOICE_LEFT_CONTEXT_ITEMS: BranchMenuItem[] = [
  ...AUDIO_LEFT_CONTEXT_ITEMS,
  {
    modality: 'audio',
    title: '音色克隆参考',
    desc: '复刻参考人声音色与语调',
    Icon: AudioLines,
  },
];

export const AUDIO_SEED15_LEFT_CONTEXT_ITEMS: BranchMenuItem[] = [
  ...AUDIO_LEFT_CONTEXT_ITEMS,
  {
    modality: 'audio',
    title: '参考音频 / 待分轨音频',
    desc: '音色克隆（最多 6 段）或音频分轨',
    Icon: AudioLines,
  },
  {
    modality: 'video',
    title: '参考视频 / 翻配源视频',
    desc: '看视频配音（TV2A/TAV2A）或多语种视频翻配',
    Icon: SquarePlay,
  },
  {
    modality: 'image',
    title: '参考人物图片',
    desc: '按画面人物气质匹配音色（与音视频互斥）',
    Icon: ImageIcon,
  },
];

export const AUDIO_SEPARATE_LEFT_CONTEXT_ITEMS: BranchMenuItem[] = [
  {
    modality: 'audio',
    title: '待分轨音频',
    desc: '接入 1 段音频拆分为人声/BGM/音效',
    Icon: AudioLines,
  },
];

export const AUDIO_DUBBING_LEFT_CONTEXT_ITEMS: BranchMenuItem[] = [
  {
    modality: 'video',
    title: '待翻配源视频',
    desc: '接入 1 段源视频进行多语种原声翻配',
    Icon: SquarePlay,
  },
];

export const DEFAULT_RIGHT_GENERATE_ITEMS: BranchMenuItem[] = [
  {
    modality: 'text',
    title: '衍生文本',
    desc: '提炼脚本、分镜拆解或文案',
    Icon: AlignLeft,
  },
  {
    modality: 'image',
    title: '衍生图片',
    desc: '生成设定图、主视觉或分镜帧',
    Icon: ImageIcon,
  },
  {
    modality: 'video',
    title: '衍生视频',
    desc: '生成动态镜头与转场画面',
    Icon: SquarePlay,
  },
  {
    modality: 'audio',
    title: '衍生音频',
    desc: '合成配乐、角色配音或音效',
    Icon: AudioLines,
  },
];

export const VIDEO_RIGHT_GENERATE_ITEMS: BranchMenuItem[] = [
  {
    modality: 'video',
    title: '续拍 / 参考视频',
    desc: '尾帧接戏或参考运镜生成下一镜',
    Icon: SquarePlay,
  },
  {
    modality: 'audio',
    title: '参考视频配音 / 翻配',
    desc: '使用 Seed Audio 1.5 看视频配音或视频翻配',
    Icon: AudioLines,
  },
  {
    modality: 'text',
    title: '衍生文本解析',
    desc: '多模态审片、提炼剧情与分镜脚本',
    Icon: AlignLeft,
  },
];

export const AUDIO_RIGHT_GENERATE_ITEMS: BranchMenuItem[] = [
  {
    modality: 'video',
    title: '衍生音驱视频',
    desc: '结合当前音频生成音画同步镜头',
    Icon: SquarePlay,
  },
  {
    modality: 'audio',
    title: '衍生克隆配音 / 音频分轨',
    desc: '克隆当前音色合成新台词，或用 1.5 拆分多轨',
    Icon: AudioLines,
  },
  {
    modality: 'text',
    title: '衍生文本解析',
    desc: '听音转写与音频内容提炼',
    Icon: AlignLeft,
  },
];

export const isLowDetailSelector = (s: { transform: [number, number, number] }) =>
  s.transform[2] < 0.38;

export function useIsSingleSelected(selected?: boolean): boolean {
  return useStore((s) => {
    if (!selected) return false;
    let count = 0;
    for (const n of s.nodes) {
      if (n.selected) {
        count++;
        if (count > 1) return false;
      }
    }
    return count === 1;
  });
}

export function fitNaturalMediaDims(
  nw: number,
  nh: number,
  fallback = { w: 256, h: 256 },
): { w: number; h: number } {
  if (!nw || !nh) return fallback;
  const aspect = nw / nh;
  const targetArea = 76000;
  let w = Math.sqrt(targetArea * aspect);
  let h = w / aspect;
  const MAX_W = 420;
  const MAX_H = 420;
  const MIN_W = 160;
  const MIN_H = 120;
  if (w > MAX_W) {
    w = MAX_W;
    h = w / aspect;
  }
  if (h > MAX_H) {
    h = MAX_H;
    w = h * aspect;
  }
  if (w < MIN_W) {
    w = MIN_W;
    h = w / aspect;
  }
  if (h < MIN_H) {
    h = MIN_H;
    w = h * aspect;
  }
  return { w: Math.round(w), h: Math.round(h) };
}

export function resolveNodePinColors(data: {
  pinColors?: Exclude<PinColor, null>[];
  pinColor?: PinColor;
}): Exclude<PinColor, null>[] {
  if (data.pinColors && data.pinColors.length > 0) return data.pinColors;
  if (data.pinColor) return [data.pinColor];
  return [];
}

export interface UpstreamNodeRefItem {
  edgeId: string;
  nodeId: string;
  title: string;
  modality: NodeModality;
  url: string;
  thumb: string;
  textPreview: string;
  slot?: string;
  duration?: number;
}

function parseTimestampSortKey(raw: unknown): number {
  if (typeof raw !== 'string' || !raw.trim()) return 0;
  const ms = Date.parse(raw);
  return Number.isFinite(ms) ? ms : 0;
}

export function useUpstreamNodeRefs(nodeId: string, enabled: boolean): UpstreamNodeRefItem[] {
  const upstreamSig = useCanvasStore((s) => {
    if (!enabled) return '';
    let sig = '';
    const edges = s.edges;
    const nodes = s.nodes;
    for (let i = 0; i < edges.length; i += 1) {
      const e = edges[i];
      if (e.target !== nodeId) continue;
      const slot = typeof e.data?.slot === 'string' ? e.data.slot : '';
      const edgeCreatedAt = typeof e.data?.created_at === 'string' ? e.data.created_at : '';
      let snap = '';
      let title = '';
      let dur = '';
      let srcCreatedAt = '';
      for (let j = 0; j < nodes.length; j += 1) {
        const n = nodes[j];
        if (n.id === e.source) {
          if (n.type === 'mediaNode') {
            title = n.data.title || '';
            srcCreatedAt = typeof n.data.created_at === 'string' ? n.data.created_at : '';
            snap = `${n.data.output?.url || ''}~${n.data.output?.thumbnail_url || ''}~${(n.data.output?.text || '').slice(0, 48)}`;
            const rawD = Number(n.data.output?.duration ?? n.data.params?.duration ?? 0);
            if (Number.isFinite(rawD) && rawD > 0) dur = String(Math.round(rawD));
          }
          break;
        }
      }
      sig += `${e.id}:${e.source}:${slot}:${edgeCreatedAt}:${srcCreatedAt}:${title}:${snap}:${dur}|`;
    }
    return sig;
  });

  return useMemo(() => {
    if (!upstreamSig) return [];
    const { edges, nodes } = useCanvasStore.getState();
    const byId = new Map(nodes.map((n) => [n.id, n]));
    const sortedIncoming = edges
      .filter((e) => e.target === nodeId)
      .sort((a, b) => {
        const edgeTsDiff =
          parseTimestampSortKey(a.data?.created_at) - parseTimestampSortKey(b.data?.created_at);
        if (edgeTsDiff !== 0) return edgeTsDiff;
        const srcA = byId.get(a.source);
        const srcB = byId.get(b.source);
        const srcTsA =
          srcA && srcA.type === 'mediaNode' ? parseTimestampSortKey(srcA.data.created_at) : 0;
        const srcTsB =
          srcB && srcB.type === 'mediaNode' ? parseTimestampSortKey(srcB.data.created_at) : 0;
        if (srcTsA !== srcTsB) return srcTsA - srcTsB;
        return a.id < b.id ? -1 : a.id > b.id ? 1 : 0;
      });
    return sortedIncoming
      .map((edge) => {
        const src = byId.get(edge.source);
        if (!src || src.type !== 'mediaNode') return null;
        const slot = typeof edge.data?.slot === 'string' ? edge.data.slot : undefined;
        const rawDur = Number(src.data.output?.duration ?? src.data.params?.duration ?? 0);
        const duration = Number.isFinite(rawDur) && rawDur > 0 ? rawDur : undefined;
        return {
          edgeId: edge.id,
          nodeId: src.id,
          title: src.data.title || src.data.modality,
          modality: src.data.modality,
          url: src.data.output?.url || src.data.output?.thumbnail_url || '',
          thumb: src.data.output?.thumbnail_url || src.data.output?.url || '',
          textPreview: src.data.output?.text || '',
          ...(slot ? { slot } : {}),
          ...(duration !== undefined ? { duration } : {}),
        };
      })
      .filter((x): x is UpstreamNodeRefItem => Boolean(x));
  }, [upstreamSig, nodeId]);
}

export function useNodeSpeechDictation(opts: {
  getCurrentPrompt: () => string;
  onTranscript: (nextPrompt: string) => void;
  focusElement?: () => void;
}) {
  const { dictating, toggleDictation, stopDictation } = useVoiceAsr({
    getCurrentText: opts.getCurrentPrompt,
    onTranscript: opts.onTranscript,
    onStarted: opts.focusElement,
    unsupportedMessage: '当前浏览器不支持语音听写，请使用 Chrome / Edge 或直接输入文字',
  });

  return { dictating, toggleDictation, stopDictation };
}
