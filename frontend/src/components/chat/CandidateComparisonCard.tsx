import { memo, useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  Check,
  Columns2,
  Crosshair,
  Music,
  Play,
  RotateCcw,
} from 'lucide-react';
import { MODALITY_DOT_COLORS } from '@/components/chat/chatHelpers';
import { MediaThumbPreview } from '@/components/common/MediaThumbPreview';
import { useAudioPlaybackStore } from '@/store/useAudioPlaybackStore';
import { useCanvasStore } from '@/store/useCanvasStore';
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
  onSendPrompt: (
    prompt: string,
    selectedNodeIds?: string[],
  ) => Promise<boolean | void> | boolean | void;
}

export const CandidateComparisonCard = memo(function CandidateComparisonCard({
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
  const [tweakNote, setTweakNote] = useState('');
  const [submitting, setSubmitting] = useState(false);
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
    const list: { node: LumenMediaNode; originalIndex: number }[] = [];
    const seen = new Set<string>();
    let slotIndex = 0;

    for (const nid of action.nodeIds ?? []) {
      if (list.length >= 6) break;
      if (!nid || seen.has(nid)) {
        slotIndex += 1;
        continue;
      }
      seen.add(nid);
      const nd = nodesById.get(nid);
      if (!nd) {
        // Preserve original slot index even when an unselected candidate node was deleted
        slotIndex += 1;
        continue;
      }
      if (nd.type === 'mediaNode') {
        list.push({ node: nd, originalIndex: slotIndex });
        slotIndex += 1;
      } else if (nd.type === 'groupNode') {
        const members = nd.data.memberNodeIds ?? [];
        if (members.length === 0) {
          slotIndex += 1;
        } else {
          for (const memberId of members) {
            if (list.length >= 6) break;
            if (!memberId || seen.has(memberId)) {
              slotIndex += 1;
              continue;
            }
            seen.add(memberId);
            const mNode = nodesById.get(memberId);
            if (mNode && mNode.type === 'mediaNode') {
              list.push({ node: mNode, originalIndex: slotIndex });
            }
            slotIndex += 1;
          }
        }
      }
    }
    return list;
  }, [action.nodeIds, nodesById]);

  const targetNodeIds = useMemo(() => {
    const ids = new Set<string>();
    for (const c of candidates) ids.add(c.node.id);
    return ids;
  }, [candidates]);

  const lastSigCacheRef = useRef<{
    ver: number;
    ids: Set<string>;
    sig: string;
  }>({ ver: -1, ids: targetNodeIds, sig: '' });

  const liveTextSig = useCanvasStore(
    useCallback(
      (s) => {
        if (targetNodeIds.size === 0) return '';
        const cache = lastSigCacheRef.current;
        if (cache.ver === s.graphMetaVersion && cache.ids === targetNodeIds) {
          return cache.sig;
        }
        let sig = '';
        for (const n of s.nodes) {
          if (n.type === 'mediaNode' && targetNodeIds.has(n.id)) {
            sig += `${n.id}:${n.data.output?.text ?? ''}\0${n.data.prompt ?? ''}|`;
          }
        }
        lastSigCacheRef.current = { ver: s.graphMetaVersion, ids: targetNodeIds, sig };
        return sig;
      },
      [targetNodeIds],
    ),
  );

  const liveTextById = useMemo(() => {
    void liveTextSig;
    const map = new Map<string, { text: string; prompt: string }>();
    if (targetNodeIds.size === 0) return map;
    for (const n of useCanvasStore.getState().nodes) {
      if (n.type === 'mediaNode' && targetNodeIds.has(n.id)) {
        map.set(n.id, {
          text: String(n.data.output?.text ?? ''),
          prompt: String(n.data.prompt ?? ''),
        });
      }
    }
    return map;
  }, [liveTextSig, targetNodeIds]);

  const settledChoice = useMemo(() => {
    if (clickedNodeId) return clickedNodeId;
    const reply = (nextMessageContent ?? '').trim();
    if (!reply) return null;
    const hasExplicitBracketTitle = /\[[^\]]+\]/.test(reply);
    for (const { node: nd } of candidates) {
      const title = (nd.data.title || '').trim();
      if (title && reply.includes(`[${title}]`)) {
        return nd.id;
      }
    }
    if (!hasExplicitBracketTitle) {
      for (const { node: nd, originalIndex } of candidates) {
        const letter = String.fromCharCode(65 + originalIndex);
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
        {candidates.map(({ node: nd, originalIndex }) => {
          const letter = String.fromCharCode(65 + originalIndex);
          const modality = nd.data.modality;
          const dotColor = MODALITY_DOT_COLORS[modality];
          const mediaUrl = nd.data.output?.url || '';
          const rawThumb = nd.data.output?.thumbnail_url || '';
          const previewUrl =
            modality === 'video' ? mediaUrl || rawThumb : rawThumb || mediaUrl;
          const videoPoster =
            modality === 'video' && rawThumb && rawThumb !== mediaUrl ? rawThumb : undefined;
          const liveInfo = liveTextById.get(nd.id);
          const liveOutputText = liveInfo ? liveInfo.text : (nd.data.output?.text || '');
          const livePrompt = liveInfo ? liveInfo.prompt : (nd.data.prompt || '');
          const textExcerpt = (liveOutputText || livePrompt).trim();
          const optionNote = (action.options?.[originalIndex] || livePrompt).trim();
          const isSelectedCard = settledChoice === nd.id;
          const isOtherDimmed = Boolean(settledChoice && !isSelectedCard);
          const ctaDisabled = readOnly || isRunBusy || submitting || Boolean(settledChoice);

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
                {(modality === 'image' || modality === 'video') && previewUrl ? (
                  <>
                    <MediaThumbPreview
                      url={previewUrl}
                      poster={videoPoster}
                      modality={modality}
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
                        onPlay={() => useAudioPlaybackStore.getState().stop()}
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
                    const cleanTweak = tweakNote.trim();
                    const prompt = cleanTweak
                      ? `我选定方案 ${letter} [${nd.data.title}]，请以此版为准继续推进下一步，并按以下微调意见优化：${cleanTweak}`
                      : `我选定方案 ${letter} [${nd.data.title}]，请以此版为准继续推进下一步`;
                    onFocusNode(nd.id);
                    setSubmitting(true);
                    void Promise.resolve(onSendPrompt(prompt, [nd.id]))
                      .then((res) => {
                        if (res !== false) {
                          setClickedNodeId(nd.id);
                          setTweakNote('');
                        }
                      })
                      .catch(() => {})
                      .finally(() => setSubmitting(false));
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

      {/* Optional Lightweight Director Tweak Input + Retry Direction */}
      {!settledChoice && !readOnly && (
        <div className="mt-2.5 flex flex-wrap items-center gap-1.5">
          <input
            type="text"
            value={tweakNote}
            disabled={isRunBusy || submitting}
            onChange={(e) => setTweakNote(e.target.value)}
            placeholder="附一句微调意见，如「保留构图，光影更暖」…"
            className="h-7 min-w-[160px] flex-1 rounded-[8px] border border-line bg-control px-2.5 text-[11px] text-fg placeholder:text-fg-faint outline-none focus:border-accent focus:bg-panel disabled:opacity-50"
          />
          <button
            type="button"
            disabled={isRunBusy || submitting}
            onClick={() => {
              const cleanTweak = tweakNote.trim();
              const allIds = candidates.map((c) => c.node.id);
              const retryPrompt = cleanTweak
                ? `这几版候选都不太满意，请换个方向重新生成候选方案，参考方向：${cleanTweak}`
                : '这几版候选都不太满意，请换个风格/构图方向重新生成几版候选方案';
              setSubmitting(true);
              void Promise.resolve(onSendPrompt(retryPrompt, allIds))
                .then((res) => {
                  if (res !== false) {
                    setTweakNote('');
                  }
                })
                .catch(() => {})
                .finally(() => setSubmitting(false));
            }}
            className="inline-flex h-7 shrink-0 items-center gap-1 rounded-[8px] border border-line bg-control px-2.5 text-[11px] font-medium text-fg-muted transition-colors hover:border-line-strong hover:bg-hover hover:text-fg disabled:opacity-45 cursor-pointer disabled:cursor-not-allowed"
          >
            <RotateCcw className="h-3 w-3" strokeWidth={1.75} />
            <span>换方向重抽</span>
          </button>
        </div>
      )}
    </div>
  );
});
