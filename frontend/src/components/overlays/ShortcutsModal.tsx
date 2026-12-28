import { labelFor } from '@/lib/collaborationLabels';
import { creationKeys, shortcut } from '@/lib/canvasShortcuts';
import { useEffect } from 'react';
import { Dialog, Kbd } from '@/components/ui';
import { LAYERS } from '@/lib/layers';
import { useRuntimeStore } from '@/store/useRuntimeStore';

function shortcutGroups(): readonly {
  title: string;
  rows: readonly [string, string][];
}[] { return [
  {
    title: labelFor("Agent 协作与引用"),
    rows: [
      [labelFor("打开或收起 Agent 面板"), 'Ctrl + J'],
      [labelFor("聚焦 Agent，在输入框键入 / 选指令"), '/'],
      [labelFor("在输入框引用角色卡或画布节点"), '@'],
      [labelFor("框选画面局部批注给 Agent"), 'A'],
      [labelFor("点击画布添加审片批注"), 'C'],
    ],
  },
  {
    title: labelFor("创建、素材库与检索"),
    rows: [
      [labelFor("快速新建节点菜单"), 'N'],
      [labelFor("新建文本 / 图片 / 音频 / 视频节点"), Object.values(creationKeys).join(' / ')],
      [labelFor("上传本地媒体到画布"), 'U'],
      [labelFor("打开素材库 / 模板 / 生成历史"), 'L'],
      [labelFor("搜索画布节点"), 'Ctrl + K / Ctrl + F'],
      [labelFor("打开个人设置与记忆管理"), 'P'],
    ],
  },
  {
    title: labelFor("画布视图与编辑"),
    rows: [
      [labelFor("抓手平移画布"), labelFor("Space + 拖拽")],
      [labelFor("框选多个节点 / 批量移动"), labelFor("左键长按拖拽")],
      [labelFor("垂直 / 水平滚动视口"), labelFor("滚轮 / Shift + 滚轮")],
      [labelFor("缩放画布视口"), labelFor("Ctrl + 滚轮")],
      [labelFor("显示 / 隐藏小地图"), 'M'],
      [labelFor("展开 / 收起左侧项目栏"), 'Ctrl + \\'],
      [labelFor("撤销 / 重做"), 'Ctrl + Z / Ctrl + Shift + Z'],
      [labelFor("复制 / 粘贴选中节点"), 'Ctrl + C / Ctrl + V'],
      [labelFor("全屏审片时编辑 / 对比上一版"), `E / ${labelFor('按住')} \\`],
    ],
  },
]; }

function ShortcutCaps({ spec }: { spec: string }) {
  const parts = shortcut(spec).split(' / ');
  return (
    <span className="inline-flex shrink-0 flex-wrap items-center justify-end gap-1">
      {parts.map((part, idx) => (
        <span key={`${part}_${idx}`} className="inline-flex items-center gap-1">
          {idx > 0 && <span className="text-[11px] text-fg-faint">/</span>}
          <Kbd>{part}</Kbd>
        </span>
      ))}
    </span>
  );
}

function isEditableTarget(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) return false;
  const tag = target.tagName;
  if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT') return true;
  return target.isContentEditable || Boolean(target.closest('[contenteditable="true"]'));
}

export function ShortcutsModal() {
  const open = useRuntimeStore((s) => s.shortcutsModalOpen);
  const setOpen = useRuntimeStore((s) => s.setShortcutsModalOpen);

  useEffect(() => {
    if (!open) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.isComposing || e.keyCode === 229) return;
      if (e.metaKey || e.ctrlKey || e.altKey) return;
      if (e.key !== '?') return;
      if (isEditableTarget(e.target)) return;
      e.preventDefault();
      e.stopPropagation();
      setOpen(false);
    };
    window.addEventListener('keydown', onKeyDown, true);
    return () => {
      window.removeEventListener('keydown', onKeyDown, true);
    };
  }, [open, setOpen]);

  return (
    <Dialog
      open={open}
      onClose={() => setOpen(false)}
      zIndex={LAYERS.MODAL}
      maxWidthClass="max-w-[580px]"
      title={labelFor("画布键盘快捷键")}
    >
      <div className="space-y-4">
        {shortcutGroups().map((g) => (
          <div key={g.title}>
            <div className="mb-1.5 px-0.5 text-[12px] font-semibold text-fg-muted">
              {g.title}
            </div>
            <div className="divide-y divide-line rounded-[12px] border border-line bg-panel px-3.5">
              {g.rows.map(([label, keySpec]) => (
                <div key={label} className="flex items-center justify-between gap-3 py-2.5">
                  <span className="text-[13px] text-fg">{label}</span>
                  <ShortcutCaps spec={keySpec} />
                </div>
              ))}
            </div>
          </div>
        ))}
      </div>
    </Dialog>
  );
}
