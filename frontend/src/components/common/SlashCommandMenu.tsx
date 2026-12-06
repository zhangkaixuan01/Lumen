import {
  Clapperboard,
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
  id: 'storyboard' | 'ab' | 'review' | 'roughcut' | 'cutout' | 'circle';
  command: string;
  title: string;
  subtitle: string;
  Icon: LucideIcon;
  template?: string;
  mode?: 'insert' | 'circle_tool';
  keywords?: readonly string[];
}

export const SLASH_DIRECTOR_COMMANDS: readonly SlashCommandItem[] = [
  {
    id: 'storyboard',
    command: '/storyboard',
    title: '全自动短片立项',
    subtitle: '规格对齐 → 角色卡锁脸 → 连续分镜视频 → 粗剪成片',
    Icon: Clapperboard,
    mode: 'insert',
    keywords: ['分镜', '短片', '立项', '故事板', '脚本'],
    template:
      '请按短片立项流程推进：若当前画布尚未确认画幅比例与视觉风格规格，请先弹出创作规格确认卡（ask_specs）与我对齐；规格明确后设计主角定妆图存为角色资产卡锁脸，再规划连续分镜视频与旁白配音并合成粗剪成片。短片主题：',
  },
  {
    id: 'ab',
    command: '/ab',
    title: '多风格 A/B 比稿选片',
    subtitle: '并行生成 3 套差异化构图/色调供挑片',
    Icon: Columns3,
    mode: 'insert',
    keywords: ['比稿', '选片', '对比', '风格'],
    template:
      '请围绕以下主题并行生成 3 版不同光影与构图风格的候选画面，完成后用比稿选片卡让我挑一版继续推进：',
  },
  {
    id: 'review',
    command: '/review',
    title: '导演全画布审片诊断',
    subtitle: '检查角色一致性与节奏并挂审片批注',
    Icon: MessageSquareCode,
    mode: 'insert',
    keywords: ['审片', '诊断', '批注', '质检'],
    template:
      '请作为导演审阅当前画布上的全部镜头与文案，检查角色一致性、光影衔接与叙事节奏，对需要优化的节点挂上审片批注（add_comment）并给出改进建议。',
  },
  {
    id: 'roughcut',
    command: '/roughcut',
    title: '一键合成粗剪成片 MP4',
    subtitle: '串联画布分镜视频 + 配音字幕导出 MP4',
    Icon: Film,
    mode: 'insert',
    keywords: ['粗剪', '合成', '成片', '导出'],
    template:
      '请将当前画布已生成的分镜视频按叙事顺序串联，搭配画布中的配音/配乐与字幕节点，直接合成为一条完整粗剪 MP4 成片节点并呈递预览。',
  },
  {
    id: 'cutout',
    command: '/cutout',
    title: '主体抠图透明底 PNG',
    subtitle: '对选中图片执行精准去背输出透明底',
    Icon: Scissors,
    mode: 'insert',
    keywords: ['抠图', '去背', '透明'],
    template:
      '请对当前选中或引用的图片执行精准主体抠图去背（transparent_bg=true），输出干净的透明底 PNG 元素节点。',
  },
  {
    id: 'circle',
    command: '/circle',
    title: '开启圈选局部精修',
    subtitle: '进入画布框选模式指定局部重绘区域',
    Icon: SquareDashedMousePointer,
    mode: 'circle_tool',
    keywords: ['圈选', '框选', '局部', '精修', '重绘'],
  },
] as const;

/**
 * Detects when prompt text begins with `/` on the first token without spaces yet.
 * Returns the lowercase query string after `/` (e.g. `""`, `"ab"`, `"分镜"`), or `null` when inactive.
 */
export function detectSlashCommandQuery(text: string): string | null {
  const match = text.match(/^\s*\/([\u4e00-\u9fa5a-zA-Z0-9_-]*)$/);
  if (!match) return null;
  return (match[1] ?? '').toLowerCase();
}

export function filterSlashCommands(query: string | null): SlashCommandItem[] {
  if (query === null) return [];
  const q = query.trim().toLowerCase();
  if (!q) return [...SLASH_DIRECTOR_COMMANDS];
  return SLASH_DIRECTOR_COMMANDS.filter(
    (cmd) =>
      cmd.id.includes(q) ||
      cmd.command.toLowerCase().includes(q) ||
      cmd.title.toLowerCase().includes(q) ||
      cmd.subtitle.toLowerCase().includes(q) ||
      Boolean(cmd.keywords?.some((kw) => kw.toLowerCase().includes(q))),
  );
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
  if (item.id === 'circle' || item.mode === 'circle_tool') {
    opts.setText('');
    opts.onCloseComposerIfTool?.();
    const rt = useRuntimeStore.getState();
    rt.setCanvasToolMode('circle');
    rt.showToast('已进入框选批注模式，在画面局部框选即可提交重绘说明', 'info');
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
  requestAnimationFrame(() => {
    opts.focusInput?.();
  });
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
  useEscapeLayer(
    commands.length > 0 && Boolean(onDismiss),
    () => {
      onDismiss?.();
      return true;
    },
    LAYERS.INLINE_POPOVER + 5,
  );

  if (commands.length === 0) return null;
  const clampedIndex = Math.min(Math.max(0, activeIndex), commands.length - 1);

  return (
    <div
      role="listbox"
      aria-label="导演快捷指令菜单"
      style={{ zIndex: LAYERS.INLINE_POPOVER }}
      onMouseDown={(e) => {
        // Prevent textarea blur before pointer click completes
        e.preventDefault();
        e.stopPropagation();
      }}
      onClick={(e) => e.stopPropagation()}
      className={`lumen-anim-popover-up-left max-h-72 w-80 overflow-y-auto rounded-[10px] border border-line-strong bg-elevated p-1.5 text-fg shadow-lm-lg ${className}`}
    >
      <div className="flex items-center justify-between px-2 py-1 text-[11px] text-fg-faint select-none">
        <span>导演快捷指令 (/)</span>
        <Kbd>↑↓ · Enter</Kbd>
      </div>

      <div className="space-y-0.5">
        {commands.map((item, idx) => {
          const isActive = idx === clampedIndex;
          const Icon = item.Icon;
          return (
            <button
              key={item.id}
              ref={(el) => {
                if (isActive) el?.scrollIntoView({ block: 'nearest' });
              }}
              type="button"
              role="option"
              aria-selected={isActive}
              onMouseEnter={() => onHoverIndex?.(idx)}
              onClick={() => onSelect(item)}
              className={`flex w-full items-start gap-2.5 rounded-[8px] px-2.5 py-2 text-left transition-colors cursor-pointer ${
                isActive
                  ? 'bg-active text-fg'
                  : 'text-fg-muted hover:bg-hover hover:text-fg'
              }`}
            >
              <span
                className={`mt-0.5 flex h-7 w-7 shrink-0 items-center justify-center rounded-[6px] border transition-colors ${
                  isActive
                    ? 'border-accent/35 bg-accent-soft text-accent'
                    : 'border-line bg-control text-fg-muted'
                }`}
              >
                <Icon className="h-3.5 w-3.5" />
              </span>

              <div className="min-w-0 flex-1">
                <div className="flex items-center justify-between gap-2">
                  <span className="truncate text-[12px] font-semibold text-fg">
                    {item.title}
                  </span>
                  <Kbd>{item.command}</Kbd>
                </div>
                <p className="mt-0.5 truncate text-[11px] text-fg-muted">
                  {item.subtitle}
                </p>
              </div>
            </button>
          );
        })}
      </div>
    </div>
  );
}
