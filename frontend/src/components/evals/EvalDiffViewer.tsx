import { useEffect, useMemo, useState } from 'react';
import {
  AlertCircle,
  Check,
  ChevronDown,
  ChevronRight,
  Copy,
  FileDiff,
  GitCompare,
  Loader2,
} from 'lucide-react';
import {
  type SpecChangedComponent,
  type SpecDiffPayload,
  type SpecVersionItem,
  fetchSpecDiffApi,
} from '@/api/adminEvals';
import { Badge, Chip, Skeleton } from '@/components/ui';

interface ParsedDiffLine {
  kind: 'hunk' | 'meta' | 'add' | 'del' | 'context';
  oldNum: number | null;
  newNum: number | null;
  prefix: string;
  text: string;
}

const HUNK_HEADER_RE = /^@@\s+-(\d+)(?:,\d+)?\s+\+(\d+)(?:,\d+)?\s+@@/;

function parseUnifiedDiff(raw: string): ParsedDiffLine[] {
  if (!raw) return [];
  const lines = raw.replace(/\r\n/g, '\n').split('\n');
  const out: ParsedDiffLine[] = [];
  let oldLine = 0;
  let newLine = 0;
  let inHunk = false;

  for (const line of lines) {
    if (line.startsWith('@@')) {
      const m = HUNK_HEADER_RE.exec(line);
      if (m) {
        oldLine = Number(m[1]) || 0;
        newLine = Number(m[2]) || 0;
      }
      inHunk = true;
      out.push({ kind: 'hunk', oldNum: null, newNum: null, prefix: '', text: line });
    } else if (!inHunk && (line.startsWith('--- ') || line.startsWith('+++ '))) {
      out.push({ kind: 'meta', oldNum: null, newNum: null, prefix: '', text: line });
    } else if (line.startsWith('+')) {
      out.push({
        kind: 'add',
        oldNum: null,
        newNum: newLine,
        prefix: '+',
        text: line.slice(1),
      });
      newLine += 1;
    } else if (line.startsWith('-')) {
      out.push({
        kind: 'del',
        oldNum: oldLine,
        newNum: null,
        prefix: '-',
        text: line.slice(1),
      });
      oldLine += 1;
    } else if (line.startsWith('\\')) {
      out.push({ kind: 'meta', oldNum: null, newNum: null, prefix: '', text: line });
    } else {
      const content = line.startsWith(' ') ? line.slice(1) : line;
      out.push({
        kind: 'context',
        oldNum: oldLine || null,
        newNum: newLine || null,
        prefix: ' ',
        text: content,
      });
      if (oldLine > 0) oldLine += 1;
      if (newLine > 0) newLine += 1;
    }
  }
  return out;
}

const SURFACE_META: Record<string, { label: string; tone: 'accent' | 'info' | 'warn' | 'neutral' }> =
  {
    prompt: { label: 'Prompt', tone: 'accent' },
    skills: { label: 'Skills', tone: 'info' },
    tools: { label: 'Tools', tone: 'warn' },
    routing: { label: 'Routing', tone: 'neutral' },
  };

const CHANGE_TYPE_LABELS: Record<string, { label: string; tone: 'ok' | 'danger' | 'info' }> = {
  added: { label: '新增', tone: 'ok' },
  removed: { label: '移除', tone: 'danger' },
  modified: { label: '变更', tone: 'info' },
};

export interface EvalDiffViewerProps {
  versions: SpecVersionItem[];
  toVersion: SpecVersionItem;
  fromVersionId: string;
  onChangeFromVersionId: (versionId: string) => void;
}

export function EvalDiffViewer({
  versions,
  toVersion,
  fromVersionId,
  onChangeFromVersionId,
}: EvalDiffViewerProps) {
  const [diff, setDiff] = useState<SpecDiffPayload | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');
  const [activeKey, setActiveKey] = useState<string>('__all__');
  const [collapsedKeys, setCollapsedKeys] = useState<Set<string>>(new Set());
  const [copiedKey, setCopiedKey] = useState<string | null>(null);

  const comparableVersions = useMemo(
    () => versions.filter((v) => v.id !== toVersion.id),
    [versions, toVersion.id],
  );

  useEffect(() => {
    setActiveKey('__all__');
    setCollapsedKeys(new Set());
  }, [toVersion.id, fromVersionId]);

  useEffect(() => {
    if (!fromVersionId || fromVersionId === toVersion.id) {
      setDiff(null);
      setError('');
      setLoading(false);
      return;
    }
    const controller = new AbortController();
    setLoading(true);
    setError('');
    fetchSpecDiffApi(fromVersionId, toVersion.id, { signal: controller.signal })
      .then((res) => {
        if (!controller.signal.aborted) setDiff(res);
      })
      .catch((err) => {
        if (!controller.signal.aborted) {
          setDiff(null);
          setError(err instanceof Error ? err.message : '加载版本差异失败');
        }
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoading(false);
      });
    return () => controller.abort();
  }, [fromVersionId, toVersion.id]);

  const changedComponents: SpecChangedComponent[] = diff?.changed_components ?? [];
  const visibleComponents = useMemo(() => {
    if (activeKey === '__all__') return changedComponents;
    return changedComponents.filter((c) => c.key === activeKey);
  }, [changedComponents, activeKey]);

  const toggleCollapse = (key: string) => {
    setCollapsedKeys((prev) => {
      const next = new Set(prev);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });
  };

  const handleCopyDiff = async (key: string, text: string) => {
    try {
      await navigator.clipboard.writeText(text);
      setCopiedKey(key);
      window.setTimeout(() => {
        setCopiedKey((cur) => (cur === key ? null : cur));
      }, 1500);
    } catch {
      // ignore clipboard errors
    }
  };

  return (
    <section className="rounded-[16px] border border-line bg-panel shadow-lm-sm">
      {/* Header & Version Selector */}
      <div className="flex flex-wrap items-center justify-between gap-3 border-b border-line px-4 py-3.5 sm:px-5">
        <div className="flex items-center gap-2">
          <GitCompare className="h-4 w-4 text-fg-muted" />
          <h3 className="text-[13.5px] font-semibold text-fg">组件与 Unified Diff 对比</h3>
          {diff && diff.has_changes && (
            <div className="flex items-center gap-1.5 font-mono text-[11px] tabular-nums">
              <span className="rounded-[5px] bg-ok/12 px-1.5 py-0.5 text-ok">
                +{diff.stats?.lines_added ?? 0}
              </span>
              <span className="rounded-[5px] bg-danger/12 px-1.5 py-0.5 text-danger">
                -{diff.stats?.lines_removed ?? 0}
              </span>
            </div>
          )}
        </div>

        <div className="flex min-w-0 flex-wrap items-center gap-2 text-[12px]">
          <span className="text-fg-faint">对比旧版：</span>
          {comparableVersions.length > 0 ? (
            <select
              aria-label="选择对比的旧版本"
              value={fromVersionId}
              onChange={(e) => onChangeFromVersionId(e.target.value)}
              className="h-7 max-w-full rounded-[9px] border border-line bg-control/75 px-2.5 text-[12px] font-mono text-fg outline-none hover:border-line-strong focus:border-accent/65 focus:bg-panel cursor-pointer"
            >
              {comparableVersions.map((v) => {
                const markers: string[] = [];
                if (v.id === toVersion.parent_version_id) markers.push('父版本');
                if (v.is_baseline) markers.push('BASELINE');
                if (v.is_live) markers.push('LIVE');
                const suffix = markers.length > 0 ? ` (${markers.join(' · ')})` : '';
                return (
                  <option key={v.id} value={v.id}>
                    {v.version_tag}
                    {suffix}
                  </option>
                );
              })}
            </select>
          ) : (
            <Badge tone="neutral">首个基准快照</Badge>
          )}
          <span className="text-fg-faint">→</span>
          <Badge tone="accent" className="font-mono">
            {toVersion.version_tag}
          </Badge>
        </div>
      </div>

      {/* Body */}
      <div className="p-4 sm:p-5">
        {comparableVersions.length === 0 ? (
          <div className="flex flex-col items-center justify-center rounded-[12px] border border-dashed border-line bg-control/30 px-4 py-10 text-center text-[12.5px] text-fg-faint">
            <FileDiff className="mb-2 h-5 w-5 opacity-60" />
            <div>当前仅有 1 个 Spec 版本快照（初始基准版）</div>
            <div className="mt-1 text-[11.5px]">
              修改提示词、技能卡、工具目录或路由策略并再次扫描快照后，可在此逐行比对差异。
            </div>
          </div>
        ) : loading ? (
          <div className="space-y-3">
            <div className="flex items-center gap-2 text-[12px] text-fg-faint">
              <Loader2 className="h-3.5 w-3.5 animate-spin" />
              <span>正在计算 4 面 Spec Unified Diff…</span>
            </div>
            <Skeleton className="h-8 w-full" />
            <Skeleton className="h-44 w-full" />
          </div>
        ) : error ? (
          <div className="flex items-center gap-2 rounded-[12px] border border-danger/30 bg-danger/10 px-3.5 py-3 text-[12.5px] text-danger">
            <AlertCircle className="h-4 w-4 shrink-0" />
            <span>{error}</span>
          </div>
        ) : !diff || !diff.has_changes || changedComponents.length === 0 ? (
          <div className="flex flex-col items-center justify-center rounded-[12px] border border-dashed border-line bg-control/30 px-4 py-10 text-center text-[12.5px] text-fg-faint">
            <FileDiff className="mb-2 h-5 w-5 opacity-60" />
            <div>所选两个 Spec 版本之间无组件内容差异</div>
          </div>
        ) : (
          <div className="space-y-4">
            {/* Component Jump Chips */}
            <div className="flex flex-wrap items-center gap-1.5">
              <Chip active={activeKey === '__all__'} onClick={() => setActiveKey('__all__')}>
                <span>全部变更 ({changedComponents.length})</span>
              </Chip>
              {changedComponents.map((comp) => {
                const surfMeta = SURFACE_META[comp.surface] ?? {
                  label: comp.surface,
                  tone: 'neutral' as const,
                };
                return (
                  <Chip
                    key={comp.key}
                    active={activeKey === comp.key}
                    onClick={() => setActiveKey(comp.key)}
                  >
                    <span className="text-[10.5px] opacity-75">{surfMeta.label}</span>
                    <span className="font-mono text-[11.5px]">{comp.key}</span>
                    <span className="font-mono text-[10.5px] text-ok">+{comp.lines_added}</span>
                    <span className="font-mono text-[10.5px] text-danger">
                      -{comp.lines_removed}
                    </span>
                  </Chip>
                );
              })}
            </div>

            {/* Unified Diff Blocks */}
            <div className="space-y-3">
              {visibleComponents.map((comp) => {
                const rawHunk = diff.hunks?.[comp.key] ?? '';
                const parsedLines = parseUnifiedDiff(rawHunk);
                const isCollapsed = collapsedKeys.has(comp.key);
                const surfMeta = SURFACE_META[comp.surface] ?? {
                  label: comp.surface,
                  tone: 'neutral' as const,
                };
                const changeMeta = CHANGE_TYPE_LABELS[comp.change_type] ?? {
                  label: comp.change_type,
                  tone: 'info' as const,
                };

                return (
                  <div
                    key={comp.key}
                    className="overflow-hidden rounded-[12px] border border-line bg-shell"
                  >
                    <div className="flex flex-wrap items-center justify-between gap-2 border-b border-line bg-control/60 px-3 py-2">
                      <button
                        type="button"
                        onClick={() => toggleCollapse(comp.key)}
                        className="flex min-w-0 items-center gap-2 text-left cursor-pointer"
                      >
                        {isCollapsed ? (
                          <ChevronRight className="h-3.5 w-3.5 shrink-0 text-fg-faint" />
                        ) : (
                          <ChevronDown className="h-3.5 w-3.5 shrink-0 text-fg-faint" />
                        )}
                        <Badge tone={surfMeta.tone}>{surfMeta.label}</Badge>
                        <span className="truncate font-mono text-[12px] font-medium text-fg">
                          {comp.key}
                        </span>
                        <Badge tone={changeMeta.tone}>{changeMeta.label}</Badge>
                      </button>

                      <div className="flex shrink-0 items-center gap-2 font-mono text-[11px] tabular-nums">
                        <span className="text-ok">+{comp.lines_added}</span>
                        <span className="text-danger">-{comp.lines_removed}</span>
                        {rawHunk && (
                          <button
                            type="button"
                            onClick={() => void handleCopyDiff(comp.key, rawHunk)}
                            className="inline-flex h-6 items-center gap-1 rounded-[6px] px-2 font-sans text-[11px] text-fg-muted hover:bg-hover hover:text-fg cursor-pointer"
                          >
                            {copiedKey === comp.key ? (
                              <>
                                <Check className="h-3 w-3 text-ok" />
                                <span className="text-ok">已复制</span>
                              </>
                            ) : (
                              <>
                                <Copy className="h-3 w-3" />
                                <span>复制</span>
                              </>
                            )}
                          </button>
                        )}
                      </div>
                    </div>

                    {!isCollapsed && (
                      <div className="max-h-[420px] overflow-auto font-mono text-[11.5px] leading-[1.6]">
                        {parsedLines.length === 0 ? (
                          <div className="px-3.5 py-4 text-fg-faint">无行级 hunk 内容</div>
                        ) : (
                          <table className="w-full border-collapse">
                            <tbody>
                              {parsedLines.map((ln, idx) => {
                                if (ln.kind === 'hunk') {
                                  return (
                                    <tr key={idx} className="bg-accent-soft/40 text-accent">
                                      <td
                                        colSpan={4}
                                        className="px-3 py-1 font-mono text-[11px] select-none"
                                      >
                                        {ln.text}
                                      </td>
                                    </tr>
                                  );
                                }
                                if (ln.kind === 'meta') {
                                  return (
                                    <tr key={idx} className="bg-control/40 text-fg-faint">
                                      <td colSpan={4} className="px-3 py-0.5 text-[11px]">
                                        {ln.text}
                                      </td>
                                    </tr>
                                  );
                                }
                                const rowCls =
                                  ln.kind === 'add'
                                    ? 'bg-ok/10 text-fg'
                                    : ln.kind === 'del'
                                      ? 'bg-danger/10 text-fg'
                                      : 'text-fg-muted';
                                const gutterCls =
                                  ln.kind === 'add'
                                    ? 'text-ok bg-ok/12'
                                    : ln.kind === 'del'
                                      ? 'text-danger bg-danger/12'
                                      : 'text-fg-faint';

                                return (
                                  <tr key={idx} className={rowCls}>
                                    <td
                                      className={`w-10 px-2 text-right text-[10.5px] tabular-nums select-none border-r border-line/60 ${gutterCls}`}
                                    >
                                      {ln.oldNum ?? ''}
                                    </td>
                                    <td
                                      className={`w-10 px-2 text-right text-[10.5px] tabular-nums select-none border-r border-line/60 ${gutterCls}`}
                                    >
                                      {ln.newNum ?? ''}
                                    </td>
                                    <td
                                      className={`w-5 text-center font-semibold select-none ${
                                        ln.kind === 'add'
                                          ? 'text-ok'
                                          : ln.kind === 'del'
                                            ? 'text-danger'
                                            : 'text-fg-faint'
                                      }`}
                                    >
                                      {ln.prefix}
                                    </td>
                                    <td className="px-2 py-0.5 whitespace-pre-wrap break-all">
                                      {ln.text || ' '}
                                    </td>
                                  </tr>
                                );
                              })}
                            </tbody>
                          </table>
                        )}
                      </div>
                    )}
                  </div>
                );
              })}
            </div>
          </div>
        )}
      </div>
    </section>
  );
}
