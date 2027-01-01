import { duplicateLabel } from '@/lib/nodeIdentity';
import { useCopy } from '@/lib/localeText';
import { useCanvasStore } from '@/store/useCanvasStore';
import { useState, type ReactNode } from 'react';
import { ArrowUpRight } from 'lucide-react';
import { Button, Dialog } from '@/components/ui';
import { LAYERS } from '@/lib/layers';
import { trackLabel, type ProjectFocus } from '@/lib/timelineReferences';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import { applyVersionChange, expandVersionReview, recheckVersionReview, type VersionReview } from '@/store/versionReview';

function close() {
  useRuntimeStore.setState({ versionReview: undefined });
}

function Rows<T>({ items, children, size = 20 }: {
  items: T[];
  children: (item: T, index: number) => ReactNode;
  size?: number;
}) {
  const [limit, setLimit] = useState(size);
  return <>
    {items.slice(0, limit).map(children)}
    {limit < items.length && <button type="button" className="text-accent hover:underline" onClick={() => setLimit(limit + size)}>
      继续查看（还有 {items.length - limit} 项）
    </button>}
  </>;
}

function MoreRelations({ review, suffix }: { review: VersionReview; suffix: (id: string) => string }) {
  const { paths } = review;
  return <div className="space-y-1">
    <button type="button" aria-expanded={!!paths} className="text-accent hover:underline"
      onClick={() => paths ? useRuntimeStore.setState({ versionReview: { ...review, paths: undefined } }) : expandVersionReview(review)}>
      {paths ? '收起可能的间接影响 · ' + paths.length : '查看可能的间接影响'}
    </button>
    {paths && <Rows items={paths}>{({ parent, child }) => (
      <p key={child.id}>「{parent.title}{suffix(parent.id)}」更新后，可能影响「{child.title}{suffix(child.id)}」</p>
    )}</Rows>}
  </div>;
}

export function VersionReviewDialog({ review }: { review: VersionReview }) {
  const { impact, version, title, hasFile } = review;
  const { inputs, projects, derived, unknown } = impact;
  const nodes = useCanvasStore(s => s.nodes);
  const copy = useCopy();
  const suffix = (id: string) => duplicateLabel(nodes, id, copy);
  const count = projects.reduce((sum, project) => sum + project.uses.length, 0);

  function inspectProject(focus: ProjectFocus) {
    if (!recheckVersionReview(review)) return;
    close();
    const rt = useRuntimeStore.getState();
    if (review.entry === 'fullscreen') rt.openFullscreenNode(null);
    rt.openStoryboardPlayer({ timelineNodeId: focus.projectId, focus });
  }

  return (
    <Dialog open onClose={close} title={'将「' + title + suffix(review.nodeId) + '」v' + version + ' 设为主版本？'}
      subtitle="已有成品不会自动重做。仅核对本画布已加载的节点和当前工程草稿。"
      zIndex={LAYERS.CONFIRM_DIALOG} dataConfirmDialog
      footer={<>
        {review.refreshed && <p role="alert" className="mr-auto text-xs text-warn">引用关系已更新，请核对新清单。</p>}
        <Button variant="ghost" onClick={close}>取消</Button>
        <Button variant="primary" onClick={() => {
          if (!recheckVersionReview(review)) return;
          close();
          void applyVersionChange(review);
        }}>设为主版本</Button>
      </>}>
      <div className="space-y-4 break-words text-[13px] leading-relaxed text-fg-muted">
        {!hasFile && <p className="text-warn">该版本未找到可用文件，切换后请核对素材。</p>}
        {!!count && <section className="space-y-2">
          <h3 className="font-semibold text-fg">使用于 {projects.length} 个工程 · {count} 处</h3>
          <p>工程保留记录的版本号，预览和渲染会读取当前素材。点击片段只查看工程，不切换主版。</p>
          <Rows items={projects} size={5}>{project => (
            <div key={project.id} className="rounded-xl border border-line bg-panel p-2.5">
              <div className="mb-1 font-medium text-fg">{project.title}{suffix(project.id)} · {project.revision == null ? '修订待核' : 'r' + project.revision}
              </div>
              <Rows items={project.uses}>{use => {
                const match = use.version === version && hasFile && !!use.clipId;
                return <button type="button" key={use.kind + use.index}
                  onClick={() => inspectProject({ ...use, projectId: project.id, revision: project.revision })}
                  className="flex w-full flex-wrap items-center gap-x-2 rounded-md px-1 py-1.5 text-left hover:bg-hover focus-visible:ring-2">
                  <span>{trackLabel(use.kind, use.index)} {use.title}</span>
                  <span className={'ml-auto text-[12px] ' + (match ? 'text-fg-muted' : 'text-warn')}>
                    {!use.clipId ? '片段标识待核' : use.version == null ? '版本待核' : '记录 v' + use.version + (match ? ' · 切换后匹配' : ' · 待复核')}
                  </span>
                  <ArrowUpRight className="h-3.5 w-3.5" />
                </button>;
              }}</Rows>
            </div>
          )}</Rows>
        </section>}
        {!!inputs.length && <section>
          <h3 className="font-semibold text-fg">后续参考 {inputs.length}</h3>
          <Rows items={inputs}>{item => <details key={item.id}>
            <summary className="cursor-pointer py-0.5">{item.title}{suffix(item.id)} · {item.slots.length} 个槽</summary>
            {item.slots.map((slot, i) => <p className="pl-4" key={i}>{i + 1}. {slot}</p>)}
          </details>}</Rows>
        </section>}
        {!!derived.length && <details>
          <summary className="cursor-pointer font-semibold text-fg">历史派生 {derived.length} · 副本保持原样</summary>
          <Rows items={derived}>{item => <p key={item.id}>{item.title}{suffix(item.id)}{item.version ? ' · 来源 v' + item.version : ''}</p>}</Rows>
        </details>}
        {!!unknown.length && <section className="text-warn">
          <h3>待核记录 {unknown.length}</h3>
          <Rows items={unknown}>{(item, i) => <p key={i}>{item.title}{suffix(item.id)} · {item.detail}</p>}</Rows>
        </section>}
        {(inputs.length > 0 || count > 0) && <MoreRelations review={review} suffix={suffix} />}
        <p className="text-[12px] text-fg-faint">画布出线 {impact.wires} 条 · 工程使用次数按片段单独统计</p>
      </div>
    </Dialog>
  );
}
