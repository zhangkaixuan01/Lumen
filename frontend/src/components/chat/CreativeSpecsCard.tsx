import { useEffect, useMemo, useRef, useState } from 'react';
import { Check, CheckCircle2, Loader2, SlidersHorizontal, Sparkles } from 'lucide-react';
import { Badge, Tooltip } from '@/components/ui';
import { getSessionGeneration } from '@/store/useNavigationStore';
import { useCanvasStore } from '@/store/useCanvasStore';
import type {
  AgentClientAction,
  CreativeSpecQuestion,
  ProductionBibleData,
} from '@/types/canvas';

const SUPPORTED_BIBLE_RATIOS = ['16:9', '9:16', '1:1', '4:3', '3:4', '21:9'] as const;

function sameDefaults(left?: ProductionBibleData | null, right?: ProductionBibleData | null) {
  const a = left ?? {};
  const b = right ?? {};
  return Object.keys(a).length === Object.keys(b).length &&
    Object.entries(a).every(([key, value]) => JSON.stringify(value) === JSON.stringify(b[key]));
}

function stripRecommendedSuffix(label: string): string {
  return label
    .replace(/\s*(?:\(推荐\)|（推荐）|\(recommended\))\s*/gi, '')
    .trim();
}

function matchSupportedRatio(text: string): string | undefined {
  for (const ratio of SUPPORTED_BIBLE_RATIOS) {
    const escaped = ratio.replace(':', '\\:');
    const re = new RegExp(`(?:^|[^0-9])${escaped}(?:$|[^0-9])`);
    if (re.test(text)) return ratio;
  }
  return undefined;
}

function extractProductionBibleFromSpecs(
  questions: CreativeSpecQuestion[],
  selectedByQ: Record<string, string[]>,
  cleanNote: string,
): Partial<ProductionBibleData> {
  const styleParts: string[] = [];
  const negativeParts: string[] = [];
  const audioParts: string[] = [];
  let matchedRatio: string | undefined;

  for (const q of questions) {
    const rawChosen = selectedByQ[q.id] ?? [];
    if (rawChosen.length === 0) continue;
    const cleanedChosen = rawChosen.map(stripRecommendedSuffix).filter(Boolean);
    if (cleanedChosen.length === 0) continue;

    const metaText = `${q.id} ${q.header} ${q.question ?? ''}`;
    const combinedVal = cleanedChosen.join('、');

    const isRatioQ = /画幅|比例|尺寸|竖屏|横屏|方图|ratio|aspect|format/i.test(metaText);
    const ratioInVal = matchSupportedRatio(combinedVal);
    if (ratioInVal && (!matchedRatio || isRatioQ)) {
      matchedRatio = ratioInVal;
    }

    if (/禁令|禁忌|避免|排除|不要|负向|严禁|禁止|negative|avoid|forbid|exclude/i.test(metaText)) {
      negativeParts.push(combinedVal);
    } else if (
      /配音|音频|语速|节奏|配乐|旁白|声音|音效|音乐|混音|闪避|audio|voice|music|bgm|pacing|tempo/i.test(
        metaText,
      )
    ) {
      audioParts.push(combinedVal);
    } else if (
      /风格|色调|影调|质感|画风|美学|视觉|基调|氛围|光影|年代|style|tone|visual|look|aesthetic|mood/i.test(
        metaText,
      )
    ) {
      styleParts.push(combinedVal);
    }
  }

  if (!matchedRatio && cleanNote) {
    matchedRatio = matchSupportedRatio(cleanNote);
  }
  if (cleanNote) {
    const negMatches = cleanNote.match(/(?:不要|严禁|禁止|避免|切忌)[^，。；,\n]+/g);
    if (negMatches && negMatches.length > 0) {
      negativeParts.push(negMatches.map((s) => s.trim()).join('；'));
    }
  }

  const extracted: Partial<ProductionBibleData> = {};
  if (matchedRatio) {
    extracted.default_ratio = matchedRatio;
  }
  if (styleParts.length > 0) {
    extracted.visual_style = styleParts.join('；');
  }
  if (negativeParts.length > 0) {
    extracted.negative_constraints = negativeParts.join('；');
  }
  if (audioParts.length > 0) {
    extracted.audio_pacing = audioParts.join('；');
  }
  return extracted;
}

function isRecommendedLabel(label: string): boolean {
  return (
    label.includes('(推荐)') ||
    label.includes('（推荐）') ||
    /\(recommended\)/i.test(label)
  );
}

/**
 * Render option labels so trailing `（推荐）` / `(推荐)` never breaks internally
 * AND never wraps orphaned onto a second line by gluing the final character to the suffix.
 */
function renderOptionLabelWithNoWrapSuffix(label: string) {
  const m = label.match(/^(.*?)(\s*(?:（推荐）|\(推荐\)|\(recommended\)))\s*$/i);
  if (!m) return label;
  const rawMain = m[1];
  const suffix = m[2].trim();
  if (!rawMain) {
    return <span className="whitespace-nowrap">{suffix}</span>;
  }
  const trimmedMain = rawMain.trimEnd();
  // Glue the last 1-2 characters with the recommended suffix inside a single nowrap span
  const glueLen = trimmedMain.length >= 2 ? 2 : trimmedMain.length;
  const head = trimmedMain.slice(0, trimmedMain.length - glueLen);
  const tail = trimmedMain.slice(trimmedMain.length - glueLen);
  return (
    <>
      {head}
      <span className="whitespace-nowrap">
        {tail}
        <span className="whitespace-nowrap">{suffix}</span>
      </span>
    </>
  );
}

function parseConfirmedReplyLines(
  replyText?: string | null,
): { header: string; value: string }[] | null {
  if (!replyText || !replyText.includes('已确认创作规格')) return null;
  const rows: { header: string; value: string }[] = [];
  for (const rawLine of replyText.split('\n')) {
    const m = rawLine.trim().match(/^[-•]\s*([^：:]+)[：:]\s*(.+)$/);
    if (m) {
      rows.push({ header: m[1].trim(), value: m[2].trim() });
    }
  }
  return rows.length > 0 ? rows : null;
}

function buildInitialSelections(
  questions: CreativeSpecQuestion[],
): Record<string, string[]> {
  const init: Record<string, string[]> = {};
  for (const q of questions) {
    const rec = q.options.find((opt) => isRecommendedLabel(opt.label));
    init[q.id] = rec ? [rec.label] : [];
  }
  return init;
}

export interface CreativeSpecsCardProps {
  action: AgentClientAction;
  isLastMessage: boolean;
  isRunBusy: boolean;
  readOnly?: boolean;
  nextMessageContent?: string | null;
  onSendPrompt: (
    text: string,
    explicitNodeIds?: string[],
  ) => Promise<boolean | void> | boolean | void;
}

export function CreativeSpecsCard({
  action,
  isLastMessage,
  isRunBusy,
  readOnly = false,
  nextMessageContent,
  onSendPrompt,
}: CreativeSpecsCardProps) {
  const questions = useMemo(() => action.questions ?? [], [action.questions]);
  const [selectedByQ, setSelectedByQ] = useState<Record<string, string[]>>(() =>
    buildInitialSelections(questions),
  );
  const [saveDefaults, setSaveDefaults] = useState(false);
  const [savedDefaults, setSavedDefaults] = useState<{
    canvasId: string; before: ProductionBibleData; after: ProductionBibleData;
  } | null>(null);
  const [saveNotice, setSaveNotice] = useState('');
  const currentBible = useCanvasStore((s) => s.canvasSettings.production_bible);
  const [note, setNote] = useState('');
  const [submitting, setSubmitting] = useState(false);
  const [dismissed, setDismissed] = useState(false);
  const [submittedRows, setSubmittedRows] = useState<
    { header: string; value: string }[] | null
  >(null);
  const prevNextMsgRef = useRef(nextMessageContent);

  useEffect(() => {
    const hadNext = Boolean(prevNextMsgRef.current?.trim());
    const hasNext = Boolean(nextMessageContent?.trim());
    prevNextMsgRef.current = nextMessageContent;
    if (hadNext && !hasNext) {
      setSubmittedRows(null);
    }
  }, [nextMessageContent]);

  const fromNext = useMemo(
    () => parseConfirmedReplyLines(nextMessageContent),
    [nextMessageContent],
  );
  const isConfirmed = Boolean(submittedRows || fromNext);
  const isLocked = isConfirmed || !isLastMessage;

  const summaryRows = useMemo(
    () => submittedRows ?? fromNext ?? [],
    [fromNext, submittedRows],
  );

  const recommendedSelections = useMemo(() => {
    const recMap: Record<string, string[]> = {};
    for (const q of questions) {
      const rec = q.options.find((opt) => isRecommendedLabel(opt.label)) ?? q.options[0];
      recMap[q.id] = rec ? [rec.label] : [];
    }
    return recMap;
  }, [questions]);

  if (questions.length === 0) return null;

  const toggleOption = (q: CreativeSpecQuestion, label: string) => {
    if (isLocked || readOnly) return;
    const isMulti = Boolean(q.multi_select ?? q.multiSelect);
    setSelectedByQ((prev) => {
      const cur = prev[q.id] ?? [];
      if (!isMulti) {
        return { ...prev, [q.id]: cur.includes(label) ? [] : [label] };
      }
      const next = cur.includes(label)
        ? cur.filter((x) => x !== label)
        : [...cur, label];
      return { ...prev, [q.id]: next };
    });
  };

  const previewDefaults = saveDefaults
    ? extractProductionBibleFromSpecs(questions, selectedByQ, note.trim()) : {};
  const defaultNames: Record<string, string> = {
    default_ratio: '画幅', visual_style: '视觉风格', negative_constraints: '限制', audio_pacing: '声音要求',
  };
  const hasAnySelection =
    questions.some((q) => (selectedByQ[q.id]?.length ?? 0) > 0) || Boolean(note.trim());

  const commitSelection = async (
    targetSelectedByQ: Record<string, string[]>,
    targetNote: string,
  ) => {
    if (readOnly || isLocked || isRunBusy || submitting) return;
    const rows: { header: string; value: string }[] = [];
    for (const q of questions) {
      const chosen = targetSelectedByQ[q.id] ?? [];
      if (chosen.length > 0) {
        rows.push({ header: q.header, value: chosen.join('、') });
      }
    }
    const cleanNote = targetNote.trim();
    if (cleanNote) {
      rows.push({ header: '补充说明', value: cleanNote });
    }
    if (rows.length === 0) return;

    const formatted = `已确认创作规格：\n${rows
      .map((r) => `- ${r.header}：${r.value}`)
      .join('\n')}`;

    const originCanvasId = useCanvasStore.getState().activeCanvasId;
    const generation = getSessionGeneration();
    setSubmitting(true);
    try {
      const result = await onSendPrompt(formatted, action.nodeIds);
      if (result === false) {
        return;
      }
      if (generation !== getSessionGeneration() || useCanvasStore.getState().activeCanvasId !== originCanvasId) {
        return;
      }
      setSubmittedRows(rows);

      const extractedBible = extractProductionBibleFromSpecs(
        questions,
        targetSelectedByQ,
        cleanNote,
      );
      const canvasStore = useCanvasStore.getState();
      if (
        saveDefaults &&
        canvasStore.canEditActiveCanvas &&
        canvasStore.activeCanvasId &&
        canvasStore.activeCanvasId === originCanvasId &&
        Object.keys(extractedBible).length > 0
      ) {
        const prevBible = canvasStore.canvasSettings.production_bible ?? {};
        if (!sameDefaults(prevBible, currentBible)) {
          setSaveNotice('画布默认规格已被修改。本次回答已发送，未覆盖新设置。');
          return;
        }
        const after = { ...prevBible, ...extractedBible, updated_at: new Date().toISOString() };
        if (await canvasStore.updateCanvasSettings({ production_bible: after }, {
          expected: currentBible ?? null,
          keys: Object.keys(extractedBible),
          onApplied: (before, effective) => {
            if (!sameDefaults(effective, currentBible)) {
              setSavedDefaults({ canvasId: originCanvasId, before, after: effective });
            }
          },
        })) {
          setSaveNotice('已更新本画布的默认规格');
        } else {
          setSaveNotice('本次回答已发送，默认规格未保存。');
        }
      }
    } catch {
      // Send aborted/failed: keep card unlocked and do not mutate production_bible
    } finally {
      setSubmitting(false);
    }
  };

  const handleConfirm = () => {
    if (!hasAnySelection) return;
    void commitSelection(selectedByQ, note);
  };

  const handleQuickStartRecommended = () => {
    if (readOnly || isLocked || isRunBusy || submitting) return;
    setSelectedByQ(recommendedSelections);
    void commitSelection(recommendedSelections, note);
  };

  if (isLocked && !isConfirmed) {
    return (
      <div className="rounded-[12px] border border-line bg-panel px-3.5 py-2.5">
        <div className="inline-flex items-center gap-1.5 text-[12px] font-medium text-fg-muted">
          <SlidersHorizontal className="h-3.5 w-3.5 shrink-0 opacity-80" strokeWidth={1.75} />
          <span>规格已由后续对话指定</span>
        </div>
      </div>
    );
  }

  if (isLocked) {
    return (
      <div className="rounded-[12px] border border-line bg-panel px-3.5 py-3">
        <div className="flex items-center justify-between gap-2">
          <div className="inline-flex items-center gap-1.5 text-[12px] font-semibold text-fg">
            <CheckCircle2 className="h-3.5 w-3.5 shrink-0 text-ok" strokeWidth={1.75} />
            <span>{action.label || '已确认创作规格'}</span>
          </div>
          <span className="rounded-[6px] border border-ok/25 bg-ok/12 px-2 py-0.5 text-[11px] leading-none font-medium text-ok">
            已锁定
          </span>
        </div>

        {saveNotice && <div role="status" className="mt-2 text-xs text-fg-muted">
          {saveNotice}
          {savedDefaults && !readOnly && (
            <button type="button" className="ml-2 text-accent" disabled={submitting} onClick={async () => {
              const store = useCanvasStore.getState();
              const current = store.canvasSettings.production_bible;
              if (store.activeCanvasId !== savedDefaults.canvasId || !store.canEditActiveCanvas ||
                  !sameDefaults(current, savedDefaults.after)) {
                setSaveNotice('默认规格已有其他改动，请在画布记忆中核对。');
                setSavedDefaults(null);
                return;
              }
              setSubmitting(true);
              try {
                if (await store.updateCanvasSettings({ production_bible: {
                  ...savedDefaults.before, updated_at: new Date().toISOString(),
                } }, { expected: savedDefaults.after })) {
                  setSaveNotice('已恢复此前的画布默认规格，本次回答不变。');
                  setSavedDefaults(null);
                }
              } finally {
                setSubmitting(false);
              }
            }}>撤销默认值更改</button>
          )}
        </div>}
        {summaryRows.length > 0 && (
          <div className="mt-2 flex flex-wrap gap-1.5">
            {summaryRows.map((row, idx) => (
              <span
                key={`${row.header}_${idx}`}
                className="inline-flex items-center gap-1 rounded-[6px] border border-line bg-control px-2.5 py-1 text-[12px] text-fg"
              >
                <span className="text-fg-faint">{row.header}：</span>
                <span className="font-medium">{row.value}</span>
              </span>
            ))}
          </div>
        )}
      </div>
    );
  }

  if (!isLocked && dismissed) {
    return (
      <div className="flex items-center justify-between gap-2 rounded-[10px] border border-line bg-panel/75 px-3 py-2 text-[12px] text-fg-muted">
        <span className="inline-flex min-w-0 items-center gap-1.5">
          <SlidersHorizontal className="h-3.5 w-3.5 shrink-0 opacity-70" strokeWidth={1.75} />
          <span className="truncate">已暂不选择（可直接发消息继续）</span>
        </span>
        <button
          type="button"
          onClick={() => setDismissed(false)}
          className="shrink-0 rounded-[6px] px-2 py-0.5 text-[11px] font-medium text-accent transition-colors hover:bg-accent-soft cursor-pointer"
        >
          重新展开
        </button>
      </div>
    );
  }

  return (
    <div className="rounded-[12px] border border-line bg-panel p-3 shadow-lm-sm">
      {/* Header */}
      <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
        <div className="inline-flex min-w-0 items-center gap-2 text-[13px] font-semibold text-fg">
          <span className="flex h-6 w-6 shrink-0 items-center justify-center rounded-[6px] bg-accent-soft text-accent">
            <SlidersHorizontal className="h-3.5 w-3.5" strokeWidth={1.75} />
          </span>
          <span className="truncate">{action.label || '确认创作规格'}</span>
          {questions.length > 1 && (
            <span className="shrink-0 text-[11px] font-normal text-fg-faint tabular-nums">
              {questions.length} 项
            </span>
          )}
        </div>

        {readOnly ? (
          <Badge tone="warn">只读</Badge>
        ) : questions.length >= 2 ? (
          <button
            type="button"
            disabled={isRunBusy || submitting}
            onClick={handleQuickStartRecommended}
            className="inline-flex h-6 shrink-0 items-center gap-1 rounded-full border border-accent/35 bg-accent-soft px-2.5 text-[11px] font-medium text-accent transition-colors hover:bg-accent/18 disabled:opacity-45 cursor-pointer disabled:cursor-not-allowed"
          >
            {submitting ? (
              <Loader2 className="h-3 w-3 animate-spin" />
            ) : (
              <Sparkles className="h-3 w-3 shrink-0" strokeWidth={1.75} />
            )}
            <span>按推荐规格直接开始</span>
          </button>
        ) : null}
      </div>

      {/* Questions */}
      <div className="space-y-2.5">
        {questions.map((q) => {
          const isMulti = Boolean(q.multi_select ?? q.multiSelect);
          const curSelected = selectedByQ[q.id] ?? [];
          const selectedDescriptions = q.options
            .filter((opt) => curSelected.includes(opt.label) && Boolean(opt.description?.trim()))
            .map((opt) =>
              isMulti && curSelected.length > 1
                ? `${stripRecommendedSuffix(opt.label)}：${opt.description!.trim()}`
                : opt.description!.trim(),
            );
          const activeDescText = selectedDescriptions.join(' · ');

          return (
            <div
              key={q.id}
              className="rounded-[8px] border border-line bg-elevated p-2.5"
            >
              <div className="mb-2 flex flex-wrap items-center gap-1.5">
                <span className="rounded-[6px] border border-line bg-control px-2 py-0.5 text-[11px] font-semibold text-fg">
                  {q.header}
                </span>
                {q.question && (
                  <span className="text-[12px] text-fg-muted">{q.question}</span>
                )}
                {isMulti && (
                  <span className="ml-auto text-[11px] text-fg-faint">可多选</span>
                )}
              </div>

              <div className="flex flex-wrap gap-1.5">
                {q.options.map((opt) => {
                  const active = curSelected.includes(opt.label);
                  const desc = opt.description?.trim();
                  return (
                    <Tooltip key={opt.label} label={desc} disabled={!desc}>
                      <button
                        type="button"
                        disabled={readOnly}
                        onClick={() => toggleOption(q, opt.label)}
                        className={`group/sopt inline-flex items-center gap-1.5 rounded-[8px] border px-2.5 py-1.5 text-left text-[12px] transition-colors cursor-pointer disabled:cursor-not-allowed disabled:opacity-60 ${
                          active
                            ? 'border-accent bg-accent-soft font-medium text-fg ring-1 ring-accent-ring'
                            : 'border-line bg-control text-fg-muted hover:border-line-strong hover:text-fg'
                        }`}
                      >
                        {active && <Check className="h-3 w-3 shrink-0 text-accent" strokeWidth={2} />}
                        <span className="leading-snug">
                          {renderOptionLabelWithNoWrapSuffix(opt.label)}
                        </span>
                      </button>
                    </Tooltip>
                  );
                })}
              </div>

              {activeDescText && (
                <p className="mt-1.5 text-[11px] leading-snug text-fg-faint">
                  {activeDescText}
                </p>
              )}
            </div>
          );
        })}
      </div>

      {/* Optional Supplementary Input + Confirm CTA */}
      <div className="mt-3 flex flex-col gap-2.5 pt-0.5">
        <input
          type="text"
          value={note}
          disabled={readOnly}
          onChange={(e) => {
            if (!readOnly) setNote(e.target.value);
          }}
          onKeyDown={(e) => {
            if (e.key === 'Enter' && !e.nativeEvent.isComposing && e.keyCode !== 229) {
              e.preventDefault();
              handleConfirm();
            }
          }}
          placeholder={
            readOnly ? '只读浏览模式下不可填写规格' : '补充说明，或直接忽略在下方自由回复（可选）...'
          }
          className="h-8 w-full rounded-[8px] border border-line bg-control px-3 text-[12px] text-fg placeholder:text-fg-faint focus:border-accent focus:bg-panel focus:ring-2 focus:ring-accent-ring focus:outline-none disabled:cursor-not-allowed disabled:opacity-60"
        />

        {!readOnly && (
          <label className="flex items-start gap-2 text-[12px] leading-5 text-fg-muted">
            <input type="checkbox" className="mt-1" checked={saveDefaults} disabled={submitting}
              onChange={(e) => setSaveDefaults(e.target.checked)} />
            <span>同时更新本画布默认规格{currentBible?.default_ratio ? '（当前画幅 ' + currentBible.default_ratio + '）' : ''}
              <small className="block">{saveDefaults
                ? '后续创作将沿用以下默认值。快捷开始按推荐选项保存。'
                : '未勾选时仅用于本轮，包括快捷采用推荐。'}</small>
              {Object.entries(previewDefaults).map(([key, value]) => (
                <small key={key} className="block break-words">{defaultNames[key]} · {String(currentBible?.[key] || '未设置')} → {String(value)}</small>
              ))}
            </span>
          </label>
        )}
        <div className="flex items-center justify-between gap-2">
          {!readOnly ? (
            <button
              type="button"
              disabled={submitting}
              onClick={() => setDismissed(true)}
              className="inline-flex h-8 items-center rounded-full border border-line bg-control px-3 text-[12px] font-medium text-fg-muted transition-colors hover:border-line-strong hover:bg-hover hover:text-fg disabled:opacity-45 cursor-pointer disabled:cursor-not-allowed"
            >
              暂不选
            </button>
          ) : (
            <span />
          )}

          <button
            type="button"
            disabled={readOnly || isRunBusy || submitting || !hasAnySelection}
            title={readOnly ? '只读模式下不可确认规格' : undefined}
            onClick={handleConfirm}
            className="lm-press inline-flex h-8 items-center gap-1.5 rounded-full bg-cta px-4 text-[12px] font-medium text-cta-fg shadow-lm-cta transition hover:bg-cta-hover disabled:opacity-45 cursor-pointer disabled:cursor-not-allowed"
          >
            {submitting ? (
              <Loader2 className="h-3.5 w-3.5 animate-spin" />
            ) : (
              <Check className="h-3.5 w-3.5" strokeWidth={2} />
            )}
            <span>
              {readOnly
                ? '等待编辑者确认规格…'
                : questions.length > 1
                  ? '确认规格并继续'
                  : '确认并继续'}
            </span>
          </button>
        </div>
      </div>
    </div>
  );
}
