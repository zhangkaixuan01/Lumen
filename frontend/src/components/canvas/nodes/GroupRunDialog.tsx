import { useLayoutEffect, useRef, useState } from 'react';
import { previewGroupPlan, type GroupPlan } from '@/api/canvasElements';
import { Button } from '@/components/ui';
import { formatCostCny } from '@/components/chat/chatHelpers';
import { waitForNodeWrites } from '@/store/canvasMutationQueue';
import { getCanvasEpoch } from '@/store/canvasSession';
import { useCanvasStore } from '@/store/useCanvasStore';
import { getSessionGeneration } from '@/store/useNavigationStore';
import { isJsonValueEqual } from '@/store/canvasHistory';

const labels = { image: '图像', text: '文字', video: '视频', audio: '音频' };

export function planChanges(before: GroupPlan, after: GroupPlan): string[] {
  const old = new Map(before.items.map(item => [item.id, item]));
  const changes: string[] = [];
  for (const item of after.items) {
    const prev = old.get(item.id);
    old.delete(item.id);
    const name = item.title || item.id;
    if (!prev) changes.push('新增 · ' + name);
    else if (prev.prompt !== item.prompt) {
      changes.push(name + ' · 提示词由「' + prev.prompt.slice(0, 100) + '」改为「' + item.prompt.slice(0, 100) + '」');
    } else if (!isJsonValueEqual(prev, item)) {
      changes.push(name + ' · 版本、输入或设置已变化');
    }
  }
  for (const item of old.values()) changes.push('移出 · ' + (item.title || item.id));
  return changes.length ? changes : ['生成依据已变化，请核对当前清单'];
}

type Props = { id: string; title: string; onCancel: () => void; onExecute: (plan: GroupPlan) => void };

export function GroupRunDialog({ id, title, onCancel, onExecute }: Props) {
  const ref = useRef<HTMLDialogElement>(null);
  const pending = useRef<AbortController | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [changes, setChanges] = useState<string[]>([]);
  const [plan, setPlan] = useState<GroupPlan>();

  const load = async (selected?: string[], confirm?: GroupPlan) => {
    if (pending.current) return;
    const request = new AbortController();
    pending.current = request;
    const epoch = getCanvasEpoch();
    const session = getSessionGeneration();
    const valid = () => !request.signal.aborted && epoch === getCanvasEpoch() && session === getSessionGeneration();
    setLoading(true);
    setError('');
    try {
      const canvas = useCanvasStore.getState();
      const group = canvas.nodes.find(n => n.id === id);
      if (!group || group.type !== 'groupNode' || !canvas.canEditActiveCanvas) throw new Error('分组已不可编辑');
      const ids = new Set(group.data.memberNodeIds);
      const watched = [id, ...ids, ...canvas.edges.filter(e => ids.has(e.target)).map(e => e.source)];
      await waitForNodeWrites(watched, undefined, 30_000, request.signal);
      if (!valid()) return;
      let next = await previewGroupPlan(id, selected, confirm?.fingerprint, request.signal);
      if (!valid()) return;
      if (confirm && next.plan_id && next.fingerprint === confirm.fingerprint) {
        onExecute(next);
        return;
      }
      if (plan) {
        const oldCopies = new Set(plan.items.filter(i => i.copy).map(i => i.id));
        const newCopies = new Set(next.items.filter(i => i.copy && !oldCopies.has(i.id)).map(i => i.id));
        if (next.selected.some(i => newCopies.has(i))) {
          next = await previewGroupPlan(id, next.selected.filter(i => !newCopies.has(i)), undefined, request.signal);
          if (!valid()) return;
        }
      }
      if (confirm) setChanges(planChanges(confirm, next));
      setPlan(next);
    } catch (e) {
      if (valid()) setError(e instanceof Error ? e.message : '无法核对执行计划');
    } finally {
      if (pending.current === request) {
        pending.current = null;
        setLoading(false);
      }
    }
  };

  useLayoutEffect(() => {
    const dialog = ref.current!;
    dialog.showModal();
    void load();
    return () => {
      pending.current?.abort();
      pending.current = null;
      // Close while the modal is attached so native focus restoration can run.
      dialog.close();
    };
  }, [id]);

  const waves = plan?.waves ?? [];
  const layers = new Map(waves.flatMap((wave, i) => wave.map(key => [key, i + 1] as const)));
  const picked = plan?.items.filter(item => layers.has(item.id)) ?? [];
  const estimate = picked.every(item => item.cost && item.model)
    ? '预估 ¥' + formatCostCny(picked.reduce((v, item) => v + (item.cost ?? 0), 0)) : '费用待核';
  return (
    <dialog ref={ref} aria-label="整组执行" onCancel={onCancel}
      className="nodrag nopan nowheel m-auto w-[440px] max-w-[94vw] rounded-2xl border border-line-strong bg-elevated p-4 text-left text-[13px] text-fg shadow-lm-lg backdrop:bg-black/35">
      <h3 className="truncate font-semibold">整组执行 · {title}</h3>
      {changes.length > 0 && <div role="alert" className="mt-2 max-h-24 overflow-auto rounded-lg bg-control p-2">
        <b>范围已变化，尚未提交。请重新核对</b>
        {changes.map((line, i) => <div className="break-words" key={i}>{line}</div>)}
      </div>}
      {error && <p role="alert" className="mt-2 text-danger">{error}</p>}
      {plan && <>
        <p className="my-2 text-fg-muted">{layers.size} 项 · {waves.length} 层 · {layers.size ? estimate : '未选择可执行项'}</p>
        <div className="max-h-[45vh] divide-y divide-line overflow-y-auto">
          {plan.items.map(item => {
            const checked = plan.selected.includes(item.id);
            const layer = layers.get(item.id);
            return <div key={item.id} className="py-2">
              <label className="flex items-center gap-2">
                <input type="checkbox" disabled={loading || !!item.reason} checked={checked}
                  onChange={() => void load(checked ? plan.selected.filter(i => i !== item.id) : [...plan.selected, item.id])} />
                <span className="min-w-0 flex-1 truncate font-medium">{item.title || item.id} · v{item.version ?? '?'}</span>
                <span className="text-xs text-fg-muted">{item.reason || item.blocked ||
                  (layer ? '第 ' + layer + ' 层 · ' + (item.copy ? '重新生成' : labels[item.type]) : '复用现有内容')}</span>
              </label>
              {!item.reason && <details className="ml-5 text-xs leading-5 text-fg-muted">
                <summary className="cursor-pointer truncate">{item.model || '自动选择模型'} · {item.prompt || '无文字提示'}</summary>
                <p>{item.cost ? '单项预估 ¥' + formatCostCny(item.cost) : '单项费用待核'}</p>
                <p className="whitespace-pre-wrap break-words">{item.prompt}</p>
                {item.inputs.map((src, i) => <div key={i}>输入 · {src.title} v{src.version ?? '?'} {src.slot}</div>)}
                {Object.keys(item.params).length > 0 && <div className="break-all">{JSON.stringify(item.params)}</div>}
              </details>}
              {item.copy && !item.reason && <p className="ml-5 text-xs text-fg-muted">派生副本 · 勾选会重新生成，可能产生费用</p>}
            </div>;
          })}
        </div>
      </>}
      <div className="mt-3 flex justify-end gap-2">
        <Button variant="ghost" size="sm" onClick={onCancel}>取消</Button>
        <Button variant="primary" size="sm" loading={loading} disabled={loading || (!error && !layers.size)}
          onClick={() => error ? void load(plan?.selected) : void load(plan?.selected, plan)}>
          {error ? '重新核对' : '确认执行 ' + layers.size + ' 项'}
        </Button>
      </div>
    </dialog>
  );
}
