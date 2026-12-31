import { duplicateLabel, nodeLabel } from '@/lib/nodeIdentity';
import { useCopy } from '@/lib/localeText';
import { TargetThumbnail, targetPreview } from './TargetThumbnail';
import { captureTurn, imageAxis, imageUseHint, pendingExclusion } from './turnBinding';
import { useMemo, useState } from 'react';
import type { CharacterCardItem, LumenNode } from '@/types/canvas';
import { useCanvasStore } from '@/store/useCanvasStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import { mediaSeconds } from '@/lib/mediaFacts';
import { buildMentionRightGuard, mentionStart, spliceAtMention } from '@/components/common/AtMentionMenu';

type Candidate = { id: string; title: string };

// Names can include spaces. Only explicit bindings count as node references.
export function unresolvedMentions(text: string, bound: Candidate[], candidates: Candidate[]) {
  const names = new Map<string, Set<string>>();
  for (const n of [...bound, ...candidates]) {
    if (!n.title) continue;
    const ids = names.get(n.title) ?? new Set<string>();
    ids.add(n.id);
    names.set(n.title, ids);
  }
  const attached = new Set(bound.map(n => n.id));
  const issues = new Map<string, { token: string; reason: string; startIndex: number; endIndex: number }>();
  for (const match of text.matchAll(new RegExp(mentionStart + /([^\s@,，。！？、：:；;!?“”「」()[\]（）]{1,48})/.source, "g"))) {
    const start = match.index! + 1;
    const rest = text.slice(start, start + 49);
    let token = match[1];
    // The menu supports names with spaces, up to 48 characters. Probe prefixes
    // instead of sorting and scanning every card for every keystroke.
    for (let end = Math.min(rest.length, 48); end > 0; end--) {
      const candidate = rest.slice(0, end);
      if (names.has(candidate) && new RegExp('^' + buildMentionRightGuard(candidate)).test(rest.slice(end))) {
        token = candidate;
        break;
      }
    }
    const ids = names.get(token);
    if (!issues.has(token) && ![...(ids ?? [])].some(id => attached.has(id))) {
      issues.set(token, { token, reason: ids && ids.size > 1 ? '同名待选' : '未绑定',
        startIndex: start - 1, endIndex: start + token.length });
    }
  }
  return [...issues.values()];
}

function availability(n: LumenNode | undefined, catalog: readonly LumenNode[], copy: ReturnType<typeof useCopy>) {
  if (!n) return '不可用或已移除';
  const label = nodeLabel(catalog, n, copy);
  if (n.type === 'groupNode') return label;
  const out = n.data.output;
  const timeline = n.data.timelineSpec ?? n.data.params?.timeline_spec;
  if (timeline && typeof timeline === 'object') {
    const clips = (timeline as Record<string, unknown>).video_clips;
    return label + (Array.isArray(clips) ? `（时间轴工程 · ${clips.length} 段）` : '（时间轴工程）');
  }
  if (n.data.modality === 'audio' && out?.url) {
    const state = out.transcript || out.subtitle_srt || out.text ? '有文字记录' : '未附转写';
    return `${label}（${mediaSeconds(out.duration)} · ${state}）`;
  }
  return label + (out?.url || out?.text ? '' : n.data.prompt ? '（仅提示词）' : '（暂无内容）');
}

export function ComposerScope({ text, nodes, refs, ambient, cards, picked }: {
  text: string; nodes: LumenNode[]; refs: string[]; ambient: string[];
  cards: CharacterCardItem[]; picked: string[];
}) {
  const copy = useCopy();
  const [search, setSearch] = useState<string | null>(null);
  const [query, setQuery] = useState('');
  const [literal, setLiteral] = useState('');
  const target = useRuntimeStore(s => s.timelineTarget);
  const styles = useRuntimeStore(s => s.composerStyleRefs);
  const bible = useCanvasStore(s => s.canvasSettings.production_bible);
  const tone = [bible?.default_ratio, bible?.visual_style, bible?.color_palette, bible?.lighting,
    bible?.camera_language, bible?.audio_pacing, bible?.negative_constraints, bible?.safe_zones,
    bible?.preset_style_id && '风格预设', bible?.preset_format_id && '格式预设'].filter(Boolean).join(' · ');
  const ignored = useRuntimeStore(s => s.literalCharacterIds);
  // The mention catalog deliberately ignores drag updates. Subscribe to the
  // spatial order only when the current instruction actually uses it.
  const spatial = refs.length + ambient.length >= 2 && imageAxis(text);
  const spatialIds = useMemo(() => new Set(spatial ? [...refs, ...ambient] : []), [spatial, refs, ambient]);
  const positions = useCanvasStore(s => spatial ? s.nodes.filter(n => spatialIds.has(n.id))
    .map(n => n.id + ':' + n.position[spatial === 'y' ? 'y' : 'x']).join('|') : '');
  const { characterIds, matches, pair, tied, axis, sides } = captureTurn(
    text, positions ? useCanvasStore.getState().nodes : nodes, refs, ambient, cards, picked, ignored,
  );
  const visible = Boolean(/不要使用|不要参考|不使用|排除|忽略/.test(text) || refs.length || ambient.length || styles.length || matches.length || text.includes('@') || (tone && text.trim()));
  const { byId, titles, disambiguate, groupName } = useMemo(() => {
    const byId = new Map<string, LumenNode>();
    const disambiguate = new Map<string, string>();
    const groupName = new Map<string, string>();
    const titles: Candidate[] = [];
    if (visible) {
      for (const n of nodes) {
        byId.set(n.id, n);
        const title = n.data.title?.replace(/^@+/, '').trim() || '';
        titles.push({ id: n.id, title });
        const suffix = duplicateLabel(nodes, n.id, copy);
        if (suffix) disambiguate.set(n.id, suffix);
        if (n.type === 'groupNode') {
          for (const id of n.data.memberNodeIds ?? []) groupName.set(id, title);
        }
      }
    }
    return { byId, titles, disambiguate, groupName };
  }, [nodes, visible, copy]);
  if (!visible) return null;
  const exclusion = pendingExclusion(text, titles);
  const roles = cards.filter(c => characterIds.includes(c.id));
  const bound = [...refs.map(id => ({ id, title: byId.get(id)?.data.title?.replace(/^@+/, '').trim() || '' })),
    ...cards.filter(c => matches.includes(c.id)).flatMap(c => [c.name, ...(c.aliases ?? [])].map(name => ({ id: c.id, title: name.replace(/^@+/, '') })))];
  const missing = text.includes('@') ? unresolvedMentions(text, bound, titles) : [];
  const issue = literal !== text && missing[0];
  const name = (id: string) => {
    const n = byId.get(id);
    if (!n) return '不可用';
    const suffix = disambiguate.get(id) ?? '';
    if (n.type === 'mediaNode') {
      const group = groupName.get(id);
      return availability(n, nodes, copy) + (group ? ` · ${group}` : '');
    }
    const members = n.data.memberNodeIds ?? [];
    const ready = members.filter(mid => {
      const child = byId.get(mid);
      return child?.type === 'mediaNode' && (child.data.output?.url || child.data.output?.text);
    });
    return `${n.data.title}${suffix}〔${ready.length}/${members.length} 项有输出 · ${members.map(mid => availability(byId.get(mid), nodes, copy)).join('、')}〕`;
  };
  const editing = target && refs.includes(target.nodeId) ? target : undefined;
  const others = refs.filter(id => id !== editing?.nodeId);
  const selection = ambient.length ? `选区提示 ${ambient.map(name).join('、')}` : '';
  const summary = [
    axis === 'mixed' ? '同时出现上下和左右，请明确目标' :
      tied ? sides.join('') + '位置重合，请明确目标' : pair.length ? pair.map((n, i) =>
      imageUseHint(text, sides[i]) + sides[i] + '图 ' + name(n.id)).join(' · ') : '',
    matches.some(id => ignored.includes(id)) && '保留角色名原文',
    editing && `精剪目标 ${name(editing.nodeId)} · ${editing.detail}`,
    others.length ? `引用 ${others.map(name).join('、')}` : '',
    selection,
    roles.length ? '角色 ' + roles.map(c => c.name).join('、') : '',
    styles.length ? '风格 ' + styles.map(s => s.title).join('、') : '',
    tone && '基调 ' + tone,
  ].filter(Boolean).join(' ｜ ');
  if (!summary && !issue && !missing.length && !exclusion) return null;
  const bind = (id: string, title: string) => {
    if (!issue || !id) return;
    const rt = useRuntimeStore.getState();
    rt.addComposerRefNodes([id]);
    rt.addComposerMentionLinkedNode(id);
    rt.setComposerDraft(spliceAtMention(text, { ...issue, query: issue.token }, title).nextText);
    setSearch(null);
  };
  return <div className="max-h-36 overflow-y-auto pr-8 text-caption leading-normal text-fg-muted"
    onClick={e => e.stopPropagation()}>
    {exclusion && <div role="status" className="flex flex-wrap items-center gap-x-2 text-warn">
      <span>“{exclusion.token}”待核对，确认前暂停读取相关素材</span>
      {exclusion.candidates.map(({ id, title }) => {
        const n = byId.get(id);
        const thumbnail = n?.type === 'mediaNode' && n.data.modality === 'image' &&
          (n.data.output?.thumbnail_url || n.data.output?.url);
        const duplicate = disambiguate.has(id);
        return <button key={id} type="button" className="inline-flex items-center gap-1 text-accent"
          onClick={() => {
            const rt = useRuntimeStore.getState();
            if (duplicate) rt.requestViewportFocus({ nodeIds: [id], highlight: true, ts: Date.now(), agent: 'requested' });
            else rt.setComposerDraft(text.slice(0, exclusion.start) + title +
              text.slice(exclusion.start + exclusion.token.length));
          }}>
          {thumbnail && <img alt="" src={thumbnail} loading="lazy" className="h-5 w-5 rounded object-contain" />}
          {duplicate ? '定位' : '排除'} {name(id)}
        </button>;
      })}
    </div>}
    {summary && <details>
      <summary className="cursor-pointer truncate text-accent" title={summary}>
        {ambient.length === 1 && summary === selection
          ? copy('选区详情', '選取詳情', 'Selection details')
          : copy('本轮范围', '本輪範圍', 'Context') + ' · ' + summary}
      </summary>
      <div className="break-words">{summary}</div>
      {[...new Set([...refs, ...ambient])].slice(0, 12).map(id => {
        const n = byId.get(id);
        if (!n) return null;
        return <button type="button" key={id} className="mr-2 inline-flex max-w-full items-center gap-1 text-accent"
          onClick={() => useRuntimeStore.getState().requestViewportFocus({ nodeIds: [id], highlight: true, ts: Date.now(), agent: 'requested' })}>
          {n.type === 'mediaNode' && <TargetThumbnail modality={n.data.modality} src={targetPreview(n.data.modality, n.data.output)} />}
          <span className="truncate">定位 {nodeLabel(nodes, n, copy)}</span>
        </button>;
      })}
      {cards.filter(c => matches.includes(c.id) && (characterIds.includes(c.id) || ignored.includes(c.id))).map(c =>
        <button key={c.id} type="button" className="mr-2 text-accent"
          onClick={() => useRuntimeStore.setState({
            literalCharacterIds: ignored.includes(c.id) ? ignored.filter(id => id !== c.id) : [...ignored, c.id],
          })}>{c.name} · {ignored.includes(c.id) ? '恢复角色引用' : '仅保留文字'}</button>)}
      {ambient.length > 0 && refs.length > 0 &&
        <div>{copy('选区只提示关注范围', '選取只提示關注範圍', 'Selection only indicates the area of interest.')}</div>}
    </details>}
    {issue ? <div className="flex flex-wrap items-center gap-x-2">
      <span role="status" className="break-all font-medium text-fg">@{issue.token} {issue.reason}{missing.length > 1 ? ` 等 ${missing.length} 项` : ''} · 将按文字发送</span>
      <button type="button" className="text-accent" onClick={() => { setSearch(issue.token); setQuery(''); }}>搜索绑定</button>
      <button type="button" className="text-accent" onClick={() => {
        const id = useCanvasStore.getState().addNode('text', undefined, { title: issue.token, executionMode: 'manual' });
        bind(id, issue.token);
      }}>新建文本节点</button>
      <button type="button" onClick={() => setLiteral(text)}>保留原文</button>
      {search === issue.token && <div className="w-full">
        <input aria-label="搜索绑定节点" placeholder="搜索画布节点" autoFocus className="w-full rounded border border-line bg-control px-2"
          value={query} onChange={e => setQuery(e.target.value)} onKeyDown={e => { e.stopPropagation(); if (e.key === 'Escape') setSearch(null); }} />
        {titles.filter(n => n.title && n.title.toLowerCase().includes(query.toLowerCase())).slice(0, 20).map(n =>
          <button key={n.id} type="button" className="block max-w-full truncate hover:text-accent"
            onClick={() => bind(n.id, n.title)}>{name(n.id)}</button>)}
      </div>}
    </div> : missing.length > 0 && <button type="button" onClick={() => setLiteral('')}>按原文发送 · {missing.map(n => '@' + n.token).join('、')} · 重新绑定</button>}
  </div>;
}
