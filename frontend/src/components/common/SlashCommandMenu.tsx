import { useId, useLayoutEffect, useRef } from 'react';
import { labelFor } from '@/lib/collaborationLabels';
import { useCopy } from '@/lib/localeText';
import {
  Clapperboard,
  Mic, Music, MessageCircle, Wand2,
  Columns3,
  Film,
  type LucideIcon,
  MessageSquareCode,
  Scissors,
  SquareDashedMousePointer,
} from 'lucide-react';
import { Kbd } from '@/components/ui';
import { useEscapeLayer } from '@/hooks/useEscapeLayer';
import { LAYERS } from '@/lib/layers';
import { useCanvasStore } from '@/store/useCanvasStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';

export interface SlashCommandItem {
  id: 'storyboard' | 'ab' | 'review' | 'roughcut' | 'cutout' | 'circle' | 'voice' | 'sound' | 'music' | 'trim' | 'edit' | 'chat';
  command: string;
  title: string;
  subtitle: string;
  Icon: LucideIcon;
  template?: string;
  mode?: 'insert' | 'circle_tool';
  keywords?: readonly string[];
}

export const SLASH_DIRECTOR_COMMANDS: readonly SlashCommandItem[] = [
  { id: 'voice', command: '/voice', get title() { return labelFor("配音与旁白"); }, Icon: Mic,
    get subtitle() { return labelFor("先写台词，再核对音色"); }, keywords: ['配音', '配音台词', '配音員', '語音', '语音', '朗读', '口播', '旁白', 'dubbing', 'tts', 'narration'],
    get template() { return labelFor("请为以下台词配音，先向我确认语气和音色。台词："); } },
  { id: 'sound', command: '/sound', get title() { return labelFor("环境声与音效"); }, Icon: Music,
    get subtitle() { return labelFor("描述声音和时长"); }, keywords: ['環境聲','环境声','环境音','音效','拟音','ambient','sfx','ambience'],
    get template() { return labelFor("请单独制作环境声，不加音乐或人声。场景和时长："); } },
  { id: 'music', command: '/music', get title() { return labelFor("原创配乐"); }, Icon: Music,
    get subtitle() { return labelFor("描述音乐情绪"); }, keywords: ['原創配樂','音樂','音乐','伴奏','配乐','soundtrack'],
    get template() { return labelFor("请制作一段原创配乐。情绪和时长："); } },
  { id: 'trim', command: '/trim', get title() { return labelFor("音频修剪"); }, Icon: Scissors,
    get subtitle() { return labelFor("选中一段音频，打开音频工坊"); }, keywords: ['修剪音频','音訊修剪','音频剪辑','裁剪音频','剪音频','audio','trim'] },
  { id: 'edit', command: '/edit', get title() { return labelFor("改图与调色"); }, Icon: Wand2,
    get subtitle() { return labelFor("保留原图并生成另一版"); }, keywords: ['改圖','修改图片','修图','修圖','改色','图片编辑','image','recolor'],
    get template() { return labelFor("请保留选中图片的原版，另做一版。需要改动的地方："); } },
  {
    id: 'storyboard',
    command: '/storyboard',
    get title() { return labelFor("全自动短片立项"); },
    get subtitle() { return labelFor("规格对齐 → 角色卡锁脸 → 连续分镜视频 → 粗剪成片"); },
    Icon: Clapperboard,
    mode: 'insert',
    keywords: ['分镜', '短片', '立项', '故事板', '脚本'],
    template:
      '请按短片立项流程推进：若当前画布尚未确认画幅比例与视觉风格规格，请先弹出创作规格确认卡与我对齐；规格明确后设计主角定妆图存为角色资产卡锁脸，再规划连续分镜视频与旁白配音并合成粗剪成片。短片主题：',
  },
  {
    id: 'ab',
    command: '/ab',
    get title() { return labelFor("多风格 A/B 比稿选片"); },
    get subtitle() { return labelFor("并行生成 3 套差异化构图/色调供挑片"); },
    Icon: Columns3,
    mode: 'insert',
    keywords: ['比稿', '选片', '对比', '风格'],
    template:
      '请围绕以下主题并行生成 3 版不同光影与构图风格的候选画面，完成后用比稿选片卡让我挑一版继续推进：',
  },
  {
    id: 'review',
    command: '/review',
    get title() { return labelFor("导演全画布审片诊断"); },
    get subtitle() { return labelFor("检查角色一致性与节奏并挂审片批注"); },
    Icon: MessageSquareCode,
    mode: 'insert',
    keywords: ['审片', '诊断', '批注', '质检'],
    template:
      '请作为导演审阅当前画布上的全部镜头与文案，检查角色一致性、光影衔接与叙事节奏，对需要优化的节点挂上审片批注并给出改进建议。',
  },
  {
    id: 'roughcut',
    command: '/roughcut',
    get title() { return labelFor("一键合成粗剪成片 MP4"); },
    get subtitle() { return labelFor("串联画布分镜视频 + 配音字幕导出 MP4"); },
    Icon: Film,
    mode: 'insert',
    keywords: ['粗剪', '合成', '成片', '导出'],
    template:
      '请将当前画布已生成的分镜视频按叙事顺序串联，搭配画布中的配音/配乐与字幕节点，直接合成为一条完整粗剪 MP4 成片节点并呈递预览。',
  },
  {
    id: 'cutout',
    command: '/cutout',
    get title() { return labelFor("主体抠图透明底 PNG"); },
    get subtitle() { return labelFor("对选中图片执行精准去背输出透明底"); },
    Icon: Scissors,
    mode: 'insert',
    keywords: ['抠图', '去背', '透明'],
    template:
      '请对当前选中或引用的图片执行精准主体抠图去背（transparent_bg=true），输出干净的透明底 PNG 元素节点。',
  },
  {
    id: 'circle',
    command: '/circle',
    get title() { return labelFor("开启圈选局部精修"); },
    get subtitle() { return labelFor("进入画布框选模式指定局部重绘区域"); },
    Icon: SquareDashedMousePointer,
    mode: 'circle_tool',
    keywords: ['圈选', '框选', '局部', '精修', '重绘'],
  },
] as const;

/**
 * Detects when prompt text begins with `/` on the first token without spaces yet.
 * Returns the original query string after `/` (e.g. `""`, `"ab"`, `"分镜"`), or `null` when inactive.
 */
export function detectSlashCommandQuery(text: string): string | null {
  const match = text.match(/^\s*\/([\p{L}\p{N}_-]*)$/u);
  if (!match) return null;
  return match[1] ?? '';
}

export function filterSlashCommands(query: string | null): SlashCommandItem[] {
  if (query === null) return [];
  const q = query.trim().toLowerCase();
  if (!q) return [...SLASH_DIRECTOR_COMMANDS];
  const hits = SLASH_DIRECTOR_COMMANDS.filter(
    (cmd) =>
      cmd.id.includes(q) ||
      cmd.command.toLowerCase().includes(q) ||
      cmd.title.toLowerCase().includes(q) ||
      cmd.subtitle.toLowerCase().includes(q) ||
      Boolean(cmd.keywords?.some((kw) => kw.toLowerCase().includes(q))),
  );
  return hits.length ? hits : [{
    id: 'chat', command: '/chat', title: labelFor("按文字发给 Agent"), subtitle: labelFor("先填入输入框，确认后再发送"),
    Icon: MessageCircle, template: query.trim(),
  }];
}

/**
 * Applies a selected slash command:
 * - For `/circle`, clears `/` and activates circle/annotate canvas mode + info toast.
 * - For template commands, replaces prompt text with the curated director template and focuses input.
 */
export function applySlashDirectorCommand(
  item: SlashCommandItem,
  opts: {
    setText: (next: string) => void;
    focusInput?: () => void;
    onCloseComposerIfTool?: () => void;
  },
): void {
  if (item.id === 'trim') {
    const rt = useRuntimeStore.getState();
    const selected = useCanvasStore.getState().nodes.filter(n => !n.hidden && n.selected &&
      n.type === 'mediaNode' && n.data.modality === 'audio' && n.data.output?.url);
    if (selected.length !== 1) {
      rt.showToast(labelFor("请先选中一段已有音频，再打开音频工坊"), 'info');
      return;
    }
    opts.setText('');
    opts.onCloseComposerIfTool?.();
    rt.openAudioStudio(selected[0].id, 'trim');
    return;
  }
  if (item.id === 'circle' || item.mode === 'circle_tool') {
    opts.setText('');
    opts.onCloseComposerIfTool?.();
    const rt = useRuntimeStore.getState();
    rt.setCanvasToolMode('circle');
    rt.showToast(labelFor("已进入框选批注模式"), 'info');
    return;
  }

  let tpl = item.template ?? '';
  if (item.id === 'storyboard') {
    const bible = useCanvasStore.getState().canvasSettings?.production_bible;
    const specParts = [
      bible?.default_ratio ? `画幅 ${bible.default_ratio}` : '',
      bible?.visual_style ? `视觉风格「${bible.visual_style}」` : '',
    ].filter(Boolean);
    if (specParts.length > 0) {
      tpl = `请沿用当前画布已确认的创作规格（${specParts.join('，')}）推进短片立项流程：先设计主角定妆图存为角色资产卡锁脸，再规划连续分镜视频与旁白配音并合成粗剪成片。短片主题：`;
    }
  }
  opts.setText(tpl);
  // Focus in the selection event. A later frame would steal the next selection or click.
  opts.focusInput?.();
}

export function SlashCommandMenu({
  commands,
  activeIndex,
  onSelect,
  onHoverIndex,
  onDismiss,
  className = '',
}: {
  commands: SlashCommandItem[];
  activeIndex: number;
  onSelect: (item: SlashCommandItem) => void;
  onHoverIndex?: (index: number) => void;
  onDismiss?: () => void;
  className?: string;
}) {
  const copy = useCopy();
  const noticeId = useId();
  useEscapeLayer(
    commands.length > 0 && Boolean(onDismiss),
    () => {
      onDismiss?.();
      return true;
    },
    LAYERS.INLINE_POPOVER + 5,
  );

  const menuRef = useRef<HTMLDivElement>(null);
  useLayoutEffect(() => {
    const menu = menuRef.current;
    const panel = menu?.closest<HTMLElement>('[data-composer-panel]');
    if (!menu || !panel) return;
    const fit = () => {
      const available = menu.getBoundingClientRect().bottom - panel.getBoundingClientRect().top - 4;
      menu.style.maxHeight = `min(18rem, ${Math.max(52, available)}px)`;
      // Only scroll the list. scrollIntoView can move the entire Agent panel.
      const option = menu.querySelector<HTMLElement>('[aria-selected="true"]');
      if (!option) return;
      const list = menu.getBoundingClientRect();
      const rect = option.getBoundingClientRect();
      if (rect.top < list.top) menu.scrollTop -= list.top - rect.top + 2;
      else if (rect.bottom > list.bottom) menu.scrollTop += rect.bottom - list.bottom + 2;
    };
    fit();
    if (typeof ResizeObserver === 'undefined') return;
    const observer = new ResizeObserver(fit);
    observer.observe(panel);
    if (menu.parentElement) observer.observe(menu.parentElement);
    return () => observer.disconnect();
  }, [commands, activeIndex]);

  if (commands.length === 0) return null;
  const clampedIndex = Math.min(Math.max(0, activeIndex), commands.length - 1);

  return (
    <div
      ref={menuRef}
      role="listbox"
      aria-label={labelFor("导演快捷指令菜单")}
      style={{ zIndex: LAYERS.INLINE_POPOVER }}
      onMouseDown={(e) => {
        // Prevent textarea blur before pointer click completes
        e.preventDefault();
        e.stopPropagation();
      }}
      onClick={(e) => e.stopPropagation()}
      className={`lumen-anim-popover-up-left max-h-72 w-80 min-w-0 overflow-y-auto overscroll-contain rounded-[10px] border border-line-strong bg-elevated/98 p-1.5 text-fg shadow-lm-lg backdrop-blur-xl ${className}`}
    >
      <div className="flex items-center justify-between px-2 py-1 text-[11px] text-fg-faint select-none">
        <span id={noticeId}>{commands.some(item => item.id !== 'trim')
          ? copy('发给 Agent 会调用模型', '傳給 Agent 會呼叫模型', 'Sending to Agent calls a model')
          : labelFor("导演快捷指令 (/)")}</span>
        <Kbd>↑↓ · Enter</Kbd>
      </div>

      <div className="space-y-0.5">
        {commands.map((item, idx) => {
          const isActive = idx === clampedIndex;
          const Icon = item.Icon;
          return (
            <button
              key={item.id}
              type="button"
              role="option"
              aria-selected={isActive}
              aria-describedby={item.id === 'trim' ? undefined : noticeId}
              title={item.subtitle}
              onMouseEnter={() => onHoverIndex?.(idx)}
              onClick={() => onSelect(item)}
              className={`flex w-full items-center gap-2 rounded-[8px] px-2 py-1.5 text-left text-[12px] transition-colors cursor-pointer ${
                isActive
                  ? 'bg-active text-fg'
                  : 'text-fg-muted hover:bg-hover hover:text-fg'
              }`}
            >
              <span
                className={`flex h-6 w-6 shrink-0 items-center justify-center rounded-[6px] border transition-colors ${
                  isActive
                    ? 'border-accent/35 bg-accent-soft text-accent'
                    : 'border-line bg-control text-fg-muted'
                }`}
              >
                <Icon className="h-3.5 w-3.5" />
              </span>

              <span className="min-w-0 flex-1 truncate font-medium text-fg">
                <span className="block truncate">{item.title}</span>
                {item.id === 'trim' && (
                  <span className="block truncate text-[10px] font-normal text-fg-muted">
                    {copy('本地工具 · 选中一段音频','本機工具 · 選取一段音訊','Local tool · Select audio')}
                  </span>
                )}
              </span>
              <Kbd>{item.command}</Kbd>
            </button>
          );
        })}
      </div>
    </div>
  );
}
