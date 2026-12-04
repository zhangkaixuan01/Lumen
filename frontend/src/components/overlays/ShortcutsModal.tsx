import { useEffect } from 'react';
import { Dialog, Kbd } from '@/components/ui';
import { LAYERS } from '@/lib/layers';
import { useRuntimeStore } from '@/store/useRuntimeStore';

const SHORTCUT_GROUPS: readonly {
  title: string;
  rows: readonly [string, string][];
}[] = [
  {
    title: 'Agent 协作与引用',
    rows: [
      ['打开/收起右侧 Agent 面板', 'Ctrl + J'],
      ['调用导演快捷指令模板', '/'],
      ['引用角色资产卡或画布节点', '@'],
      ['框选画面局部批注给 Agent', 'A'],
      ['点击画布添加审片批注', 'C'],
    ],
  },
  {
    title: '创建、素材库与检索',
    rows: [
      ['快速新建节点菜单', 'N'],
      ['新建文本 / 图片 / 视频节点', 'T / I / V'],
      ['上传本地媒体到画布', 'U'],
      ['打开素材库 / 模板 / 生成历史', 'L'],
      ['搜索画布节点', 'Ctrl + K / Ctrl + F'],
      ['打开个人设置与记忆管理', 'P'],
    ],
  },
  {
    title: '画布视图与编辑',
    rows: [
      ['抓手平移画布', 'Space + 拖拽'],
      ['框选多个节点 / 批量移动', '左键长按拖拽'],
      ['垂直 / 水平滚动视口', '滚轮 / Shift + 滚轮'],
      ['缩放画布视口', 'Ctrl + 滚轮'],
      ['显示 / 隐藏小地图', 'M'],
      ['展开 / 收起左侧项目栏', 'Ctrl + \\'],
      ['撤销 / 重做', 'Ctrl + Z / Ctrl + Shift + Z'],
      ['复制 / 粘贴选中节点', 'Ctrl + C / Ctrl + V'],
      ['全屏审片时编辑 / 对比上一版', 'E / 按住 \\'],
    ],
  },
];

function ShortcutCaps({ spec }: { spec: string }) {
  const parts = spec.split(' / ');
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
      maxWidthClass="max-w-[560px]"
      title="画布键盘快捷键"
      subtitle="掌握高频快捷键，在无限画布与右侧 Agent 面板间高效切换"
    >
      <div className="space-y-4">
        {SHORTCUT_GROUPS.map((g) => (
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
