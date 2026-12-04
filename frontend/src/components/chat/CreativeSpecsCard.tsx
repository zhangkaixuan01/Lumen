import { useEffect, useMemo, useRef, useState } from 'react';
import { Check, CheckCircle2, SlidersHorizontal } from 'lucide-react';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import type { AgentClientAction, CreativeSpecQuestion } from '@/types/canvas';

function isRecommendedLabel(label: string): boolean {
  return (
    label.includes('(推荐)') ||
    label.includes('（推荐）') ||
    /\(recommended\)/i.test(label)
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
  onSendPrompt: (text: string, explicitNodeIds?: string[]) => void;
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
  const [note, setNote] = useState('');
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

  if (questions.length === 0) return null;

  const toggleOption = (q: CreativeSpecQuestion, label: string) => {
    if (isLocked || readOnly) return;
    const isMulti = Boolean(q.multi_select ?? q.multiSelect);
    setSelectedByQ((prev) => {
      const cur = prev[q.id] ?? [];
      if (!isMulti) {
        return { ...prev, [q.id]: [label] };
      }
      const next = cur.includes(label)
        ? cur.filter((x) => x !== label)
        : [...cur, label];
      return { ...prev, [q.id]: next };
    });
  };

  const hasAnySelection =
    questions.some((q) => (selectedByQ[q.id]?.length ?? 0) > 0) || Boolean(note.trim());

  const handleConfirm = () => {
    if (readOnly || isLocked || isRunBusy || !hasAnySelection) return;
    const rows: { header: string; value: string }[] = [];
    for (const q of questions) {
      const chosen = selectedByQ[q.id] ?? [];
      if (chosen.length > 0) {
        rows.push({ header: q.header, value: chosen.join('、') });
      }
    }
    const cleanNote = note.trim();
    if (cleanNote) {
      rows.push({ header: '补充说明', value: cleanNote });
    }
    if (rows.length === 0) return;

    const providerStatus = useRuntimeStore.getState().providerStatus;
    if (!(providerStatus.loaded && !providerStatus.deepseekEnabled)) {
      setSubmittedRows(rows);
    }
    const formatted = `已确认创作规格：\n${rows
      .map((r) => `- ${r.header}：${r.value}`)
      .join('\n')}`;
    onSendPrompt(formatted, action.nodeIds);
  };

  if (isLocked && !isConfirmed) {
    return (
      <div className="rounded-[12px] border border-line bg-panel px-3.5 py-2.5">
        <div className="flex items-center justify-between gap-2">
          <div className="inline-flex items-center gap-1.5 text-[12px] font-medium text-fg-muted">
            <SlidersHorizontal className="h-3.5 w-3.5 shrink-0 opacity-80" strokeWidth={1.75} />
            <span>规格已由后续对话指定</span>
          </div>
          <span className="rounded-[6px] border border-line bg-control px-2 py-0.5 text-[11px] font-medium text-fg-faint">
            已通过对话继续
          </span>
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

  return (
    <div className="rounded-[12px] border border-line bg-panel p-3 shadow-lm-sm">
      {/* Header */}
      <div className="mb-3 flex items-center justify-between gap-2">
        <div className="inline-flex items-center gap-2 text-[13px] font-semibold text-fg">
          <span className="flex h-6 w-6 items-center justify-center rounded-[6px] bg-accent-soft text-accent">
            <SlidersHorizontal className="h-3.5 w-3.5" strokeWidth={1.75} />
          </span>
          <span>{action.label || '确认创作规格'}</span>
        </div>
        <span className="text-[11px] text-fg-faint tabular-nums">
          共 {questions.length} 项规格
        </span>
      </div>

      {/* Questions */}
      <div className="space-y-2.5">
        {questions.map((q) => {
          const isMulti = Boolean(q.multi_select ?? q.multiSelect);
          const curSelected = selectedByQ[q.id] ?? [];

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
                  return (
                    <button
                      key={opt.label}
                      type="button"
                      disabled={readOnly}
                      title={readOnly ? '只读模式下不可选择规格' : opt.description}
                      onClick={() => toggleOption(q, opt.label)}
                      className={`group/sopt inline-flex items-center gap-1.5 rounded-[8px] border px-2.5 py-1.5 text-left text-[12px] transition-colors cursor-pointer disabled:cursor-not-allowed disabled:opacity-60 ${
                        active
                          ? 'border-accent bg-accent-soft font-medium text-fg ring-1 ring-accent-ring'
                          : 'border-line bg-control text-fg-muted hover:border-line-strong hover:text-fg'
                      }`}
                    >
                      {active && <Check className="h-3 w-3 shrink-0 text-accent" strokeWidth={2} />}
                      <span className="leading-snug">{opt.label}</span>
                      {opt.description && (
                        <span
                          className={`text-[11px] leading-snug ${
                            active ? 'text-fg-muted' : 'text-fg-faint'
                          }`}
                        >
                          · {opt.description}
                        </span>
                      )}
                    </button>
                  );
                })}
              </div>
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
          placeholder={readOnly ? '只读浏览模式下不可填写规格' : '补充说明（可选）...'}
          className="h-8 w-full rounded-[8px] border border-line bg-control px-3 text-[12px] text-fg placeholder:text-fg-faint focus:border-accent focus:bg-panel focus:ring-2 focus:ring-accent-ring focus:outline-none disabled:cursor-not-allowed disabled:opacity-60"
        />

        <div className="flex items-center justify-end">
          <button
            type="button"
            disabled={readOnly || isRunBusy || !hasAnySelection}
            title={readOnly ? '只读模式下不可确认规格' : undefined}
            onClick={handleConfirm}
            className="lm-press inline-flex h-8 items-center gap-1.5 rounded-[8px] bg-accent px-3.5 text-[12px] font-medium text-accent-fg transition hover:bg-accent-hover disabled:opacity-45 cursor-pointer disabled:cursor-not-allowed"
          >
            <Check className="h-3.5 w-3.5" strokeWidth={2} />
            <span>{readOnly ? '等待编辑者确认规格…' : '确认规格并继续'}</span>
          </button>
        </div>
      </div>
    </div>
  );
}
