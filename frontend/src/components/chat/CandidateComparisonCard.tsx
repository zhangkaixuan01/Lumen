import { useEffect, useMemo, useRef, useState } from 'react';
import {
  Check,
  Columns2,
  Crosshair,
  Music,
  Play,
} from 'lucide-react';
import { MODALITY_DOT_COLORS } from '@/components/chat/chatHelpers';
import { MediaThumbPreview } from '@/components/common/MediaThumbPreview';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import type {
  AgentClientAction,
  LumenMediaNode,
  LumenNode,
  NodeModality,
} from '@/types/canvas';

const MODALITY_LABELS: Record<NodeModality, string> = {
  image: '图片',
  video: '视频',
  audio: '音频',
  text: '文本',
};

export interface CandidateComparisonCardProps {
  action: AgentClientAction;
  nodesById: Map<string, LumenNode>;
  isRunBusy: boolean;
  readOnly?: boolean;
  nextMessageContent?: string | null;
  onFocusNode: (nodeId: string) => void;
  onPreviewNode: (nodeId: string) => void;
  onSendPrompt: (prompt: string, selectedNodeIds?: string[]) => void;
}

export function CandidateComparisonCard({
  action,
  nodesById,
  isRunBusy,
  readOnly = false,
  nextMessageContent,
  onFocusNode,
  onPreviewNode,
  onSendPrompt,
}: CandidateComparisonCardProps) {
  const [clickedNodeId, setClickedNodeId] = useState<string | null>(null);
  const prevNextMsgRef = useRef(nextMessageContent);

  useEffect(() => {
    const hadNext = Boolean(prevNextMsgRef.current?.trim());
    const hasNext = Boolean(nextMessageContent?.trim());
    prevNextMsgRef.current = nextMessageContent;
    if (hadNext && !hasNext) {
      setClickedNodeId(null);
    }
  }, [nextMessageContent]);

  const candidates = useMemo(() => {
    const list: LumenMediaNode[] = [];
    const seen = new Set<string>();
    const collect = (nid: string) => {
      if (!nid || seen.has(nid) || list.length >= 6) return;
      seen.add(nid);
      const nd = nodesById.get(nid);
      if (!nd) return;
      if (nd.type === 'mediaNode') {
        list.push(nd);
      } else if (nd.type === 'groupNode') {
        for (const memberId of nd.data.memberNodeIds ?? []) {
          collect(memberId);
          if (list.length >= 6) break;
        }
      }
    };
    for (const nid of action.nodeIds ?? []) {
      collect(nid);
      if (list.length >= 6) break;
    }
    return list;
  }, [action.nodeIds, nodesById]);

  const settledChoice = useMemo(() => {
    if (clickedNodeId) return clickedNodeId;
    const reply = (nextMessageContent ?? '').trim();
    if (!reply) return null;
    const hasExplicitBracketTitle = /\[[^\]]+\]/.test(reply);
    for (let idx = 0; idx < candidates.length; idx += 1) {
      const nd = candidates[idx];
      const title = (nd.data.title || '').trim();
      if (title && reply.includes(`[${title}]`)) {
        return nd.id;
      }
    }
    if (!hasExplicitBracketTitle) {
      for (let idx = 0; idx < candidates.length; idx += 1) {
        const nd = candidates[idx];
        const letter = String.fromCharCode(65 + idx);
        const letterRe = new RegExp(`方案\\s*${letter}(?![A-Za-z])`, 'i');
        if (letterRe.test(reply)) {
          return nd.id;
        }
      }
    }
    return null;
  }, [candidates, clickedNodeId, nextMessageContent]);

  if (candidates.length === 0) return null;

  const headerTitle =
    action.label && action.label !== '查看节点预览' ? action.label : '方案比稿选片';

  return (
    <div className="rounded-[12px] border border-line bg-panel p-3 shadow-lm-sm">
      {/* Header */}
      <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
        <div className="flex min-w-0 items-center gap-2">
          <span className="flex h-6 w-6 shrink-0 items-center justify-center rounded-[6px] border border-line bg-control text-fg-muted">
            <Columns2 className="h-3.5 w-3.5" strokeWidth={1.75} />
          </span>
          <span className="truncate text-[13px] font-semibold text-fg">
            {headerTitle}
          </span>
          <span className="shrink-0 rounded-[6px] border border-line bg-control px-1.5 py-0.5 font-mono text-[11px] leading-none font-medium text-fg-muted tabular-nums">
            {candidates.length} 组候选
          </span>
        </div>

        {settledChoice ? (
          <span className="inline-flex items-center gap-1 rounded-[6px] border border-ok/25 bg-ok/12 px-2 py-0.5 text-[11px] leading-none font-medium text-ok">
            <Check className="h-3 w-3" strokeWidth={2} />
            <span>已选定推进</span>
          </span>
        ) : (
          <span className="text-[11px] text-fg-faint">
            点击预览大图 · 选定一版继续推进
          </span>
        )}
      </div>

      {/* Container-Responsive Comparison Grid */}
      <div className="grid grid-cols-1 gap-2.5 @[360px]/copilot:grid-cols-2">
        {candidates.map((nd, idx) => {
          const letter = String.fromCharCode(65 + idx);
          const modality = nd.data.modality;
          const dotColor = MODALITY_DOT_COLORS[modality];
          const mediaUrl = nd.data.output?.url || '';
          const thumbUrl = nd.data.output?.thumbnail_url || mediaUrl;
          const textExcerpt = (nd.data.output?.text || nd.data.prompt || '').trim();
          const optionNote = (action.options?.[idx] || nd.data.prompt || '').trim();
          const isSelectedCard = settledChoice === nd.id;
          const isOtherDimmed = Boolean(settledChoice && !isSelectedCard);
          const ctaDisabled = readOnly || isRunBusy || Boolean(settledChoice);

          return (
            <div
              key={nd.id}
              className={`group/cand flex flex-col overflow-hidden rounded-[8px] border bg-elevated transition-colors ${
                isSelectedCard
                  ? 'border-ok ring-1 ring-ok/30'
                  : 'border-line hover:border-line-strong'
              } ${isOtherDimmed ? 'opacity-65' : ''}`}
            >
              {/* Visual Preview */}
              <div
                onClick={() => onPreviewNode(nd.id)}
                className="relative h-32 overflow-hidden bg-canvas cursor-pointer"
              >
                {(modality === 'image' || modality === 'video') && thumbUrl ? (
                  <>
                    <MediaThumbPreview
                      url={modality === 'video' && mediaUrl ? mediaUrl : thumbUrl}
                      alt={nd.data.title}
                      className="h-full w-full object-cover transition-transform duration-200 group-hover/cand:scale-[1.025]"
                    />
                    {modality === 'video' && (
                      <span className="pointer-events-none absolute right-2 bottom-2 flex h-6 w-6 items-center justify-center rounded-full bg-black/65 text-white backdrop-blur-xs">
                        <Play className="h-3 w-3 fill-current" />
                      </span>
                    )}
                  </>
                ) : modality === 'audio' ? (
                  <div
                    onClick={(e) => e.stopPropagation()}
                    className="flex h-full w-full flex-col items-center justify-center gap-2 px-3"
                  >
                    <Music className="h-5 w-5 text-mod-audio" strokeWidth={1.75} />
                    {mediaUrl ? (
                      <audio
                        controls
                        preload="metadata"
                        src={mediaUrl}
                        className="h-7 w-full max-w-[220px]"
                      />
                    ) : (
                      <span className="text-[11px] text-fg-faint">音频方案</span>
                    )}
                  </div>
                ) : (
                  <div className="flex h-full w-full items-start overflow-hidden p-3 pt-8">
                    <p className="line-clamp-4 text-[12px] leading-relaxed text-fg-muted">
                      {textExcerpt || '文本候选方案'}
                    </p>
                  </div>
                )}

                {/* Candidate Label Badge */}
                <span className="pointer-events-none absolute top-2 left-2 inline-flex items-center gap-1.5 rounded-[6px] border border-white/12 bg-black/70 px-2 py-0.5 text-[11px] font-medium text-white backdrop-blur-xs">
                  <span
                    className="h-1.5 w-1.5 shrink-0 rounded-full"
                    style={{ backgroundColor: dotColor }}
                  />
                  <span>方案 {letter}</span>
                  <span className="opacity-55">·</span>
                  <span className="opacity-90">{MODALITY_LABELS[modality]}</span>
                </span>

                {/* Selected Badge */}
                {isSelectedCard && (
                  <span className="pointer-events-none absolute top-2 right-2 inline-flex items-center gap-1 rounded-[6px] bg-ok px-2 py-0.5 text-[11px] font-medium text-white dark:text-[#072116] shadow-2xs">
                    <Check className="h-3 w-3 stroke-[2.2]" />
                    <span>已选定</span>
                  </span>
                )}
              </div>

              {/* Optional Style / Angle Note */}
              {optionNote && (
                <div className="border-b border-line px-2.5 py-1.5">
                  <p
                    title={optionNote}
                    className="line-clamp-2 text-[11px] leading-relaxed text-fg-muted"
                  >
                    {optionNote}
                  </p>
                </div>
              )}

              {/* Footer: Title + Locate + Select CTA */}
              <div className="mt-auto flex flex-col gap-2 px-2.5 py-2">
                <div className="flex items-center justify-between gap-1.5">
                  <span
                    title={nd.data.title}
                    className="min-w-0 flex-1 truncate text-[12px] font-medium text-fg"
                  >
                    {nd.data.title}
                  </span>

                  <button
                    type="button"
                    title="在画布中定位该节点"
                    onClick={() => onFocusNode(nd.id)}
                    className="inline-flex shrink-0 items-center gap-1 rounded-[6px] border border-line bg-control px-1.5 py-1 text-[11px] font-medium text-fg-muted transition-colors hover:border-line-strong hover:text-fg cursor-pointer"
                  >
                    <Crosshair className="h-3 w-3" strokeWidth={1.75} />
                    <span>定位</span>
                  </button>
                </div>

                <button
                  type="button"
                  disabled={ctaDisabled}
                  title={
                    readOnly
                      ? '只读浏览模式下不可选定方案'
                      : settledChoice
                        ? '本轮已选定候选方案'
                        : `选定方案 ${letter} 并继续推进`
                  }
                  onClick={() => {
                    if (ctaDisabled) return;
                    const providerStatus = useRuntimeStore.getState().providerStatus;
                    if (!(providerStatus.loaded && !providerStatus.deepseekEnabled)) {
                      setClickedNodeId(nd.id);
                    }
                    onFocusNode(nd.id);
                    onSendPrompt(
                      `我选定方案 ${letter} [${nd.data.title}]，请以此版为准继续推进下一步`,
                      [nd.id],
                    );
                  }}
                  className={`inline-flex h-7 w-full items-center justify-center gap-1.5 rounded-full text-[12px] font-medium transition-colors cursor-pointer disabled:cursor-not-allowed ${
                    isSelectedCard
                      ? 'border border-ok/30 bg-ok/12 text-ok'
                      : 'lm-press bg-cta text-cta-fg shadow-lm-cta hover:bg-cta-hover disabled:opacity-45'
                  }`}
                >
                  <Check className="h-3.5 w-3.5" strokeWidth={2} />
                  <span>{isSelectedCard ? '已选定此版' : '选定此版推进'}</span>
                </button>
              </div>
            </div>
          );
        })}
      </div>
    </div>
  );
}
