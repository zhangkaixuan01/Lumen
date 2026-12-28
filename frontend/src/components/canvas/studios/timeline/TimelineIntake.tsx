import { useState } from 'react';
import type { LumenEdge } from '@/types/canvas';
import { activeMediaVersion } from '@/lib/mediaNodeRules';
import { versionLabel } from '@/lib/mediaFacts';
import type { InitialTimelinePlan } from './timelineMath';

export function originalClips(plan: InitialTimelinePlan, edges: LumenEdge[]) {
  const ids = new Set(plan.videos.map(n => n.id));
  const parents = new Set<string>();
  for (const video of plan.videos) {
    const out = video.data.output;
    const source = activeMediaVersion(out) ?? out;
    const parent = source?.origin_node_id;
    if (parent && ids.has(parent) && parent !== video.id && ['视频修剪', '视频切分', '字幕成片'].includes(source.operation || '')) {
      parents.add(parent);
    } else if (!parent && /·\s*(字幕成片|截取片段|修剪片段|片段\s*\d*)$/.test(video.data.title)) {
      const from = edges.filter(e => e.target === video.id && ids.has(e.source));
      if (from.length === 1) parents.add(from[0].source);
    }
  }
  return parents;
}

export function selectShots(plan: InitialTimelinePlan, omit: Set<string>): InitialTimelinePlan {
  return {
    ...plan, videos: plan.videos.filter(n => !omit.has(n.id)),
    perClipVoice: plan.perClipVoice.filter((_, i) => !omit.has(plan.videos[i].id)),
  };
}

export type Intake = { plan: InitialTimelinePlan; parents: Set<string>; apply: (plan: InitialTimelinePlan) => void };

export function TimelineIntake({ intake, cancel }: { intake: Intake; cancel: () => void }) {
  const { plan, parents, apply } = intake;
  const [omit, setOmit] = useState(parents);
  return <div className="w-[min(460px,96vw)] rounded-2xl border border-line bg-panel p-5 text-sm text-fg shadow-lm-lg"
    onClick={e => e.stopPropagation()}>
    <h2 className="font-semibold">确认入剪镜头</h2>
    <p className="my-2 text-xs text-fg-muted">母片和修剪版同时在候选中，已默认略过母片。可勾选保留两段，或清空后从素材栏重排。</p>
    <div className="max-h-[45vh] overflow-auto">
      {plan.videos.map(n => <label key={n.id} className="flex items-center gap-2 py-2">
        <input type="checkbox" checked={!omit.has(n.id)} onChange={() => {
          const next = new Set(omit);
          if (next.has(n.id)) next.delete(n.id); else next.add(n.id);
          setOmit(next);
        }} />
        <span className="truncate">{versionLabel(n)}</span>
        {parents.has(n.id) && <span className="shrink-0 text-xs text-fg-muted">母片</span>}
      </label>)}
    </div>
    <div className="mt-3 flex flex-wrap justify-end gap-4 text-xs">
      <button autoFocus onClick={cancel}>取消</button>
      <button onClick={() => apply({ videos: [], perClipVoice: [], bgm: null, globalVoice: null, subtitleNode: null })}>清空重排</button>
      <button className="rounded-lg bg-accent px-3 py-2 text-white" disabled={omit.size >= plan.videos.length}
        onClick={() => apply(selectShots(plan, omit))}>使用 {plan.videos.length - omit.size} 段</button>
    </div>
  </div>;
}
