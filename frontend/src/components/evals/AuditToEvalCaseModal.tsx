import { useEffect, useState } from 'react';
import {
  AlertCircle,
  AlertTriangle,
  CheckCircle2,
  FlaskConical,
  Loader2,
  RefreshCw,
  ShieldCheck,
} from 'lucide-react';
import {
  type AuditToEvalCasePreviewResponse,
  type EvalCaseItem,
  type EvalSeverity,
  type EvalSuite,
  type EvalTurn,
  createEvalCaseFromAuditApi,
  previewAuditToEvalCaseApi,
} from '@/api/adminEvals';
import { Badge, Button, Dialog, Input, Skeleton, Textarea } from '@/components/ui';
import { LAYERS } from '@/lib/layers';
import { useRuntimeStore } from '@/store/useRuntimeStore';

const SUITE_OPTIONS: ReadonlyArray<{ value: EvalSuite; label: string }> = [
  { value: 'prod_regression', label: 'prod_regression · 线上回归集（推荐）' },
  { value: 'smoke', label: 'smoke · 冒烟集' },
  { value: 'core_canvas', label: 'core_canvas · 画布编排' },
  { value: 'multimodal_pe', label: 'multimodal_pe · 多模态 PE' },
  { value: 'safety_boundary', label: 'safety_boundary · 安全防误杀' },
];

const SELECT_CLS =
  'h-8 w-full rounded-[10px] border border-line bg-control/65 px-2.5 pr-7 text-[12px] text-fg outline-none transition-[border-color,background-color,box-shadow] duration-150 hover:border-line-strong focus:border-accent/65 focus:bg-panel focus:ring-2 focus:ring-accent-ring cursor-pointer';

export interface AuditToEvalCaseModalProps {
  open: boolean;
  auditId: string | null;
  onClose: () => void;
  onCreated: (created: EvalCaseItem) => void;
  onSelectAuditId?: (nextAuditId: string) => void;
}

export function AuditToEvalCaseModal({
  open,
  auditId,
  onClose,
  onCreated,
  onSelectAuditId,
}: AuditToEvalCaseModalProps) {
  const showToast = useRuntimeStore((s) => s.showToast);

  const [preview, setPreview] = useState<AuditToEvalCasePreviewResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [loadError, setLoadError] = useState('');
  const [reloadTick, setReloadTick] = useState(0);

  const [caseKey, setCaseKey] = useState('');
  const [suite, setSuite] = useState<EvalSuite>('prod_regression');
  const [title, setTitle] = useState('');
  const [description, setDescription] = useState('');
  const [severity, setSeverity] = useState<EvalSeverity>('normal');
  const [turns, setTurns] = useState<EvalTurn[]>([{ user: '' }]);
  const [codeChecksText, setCodeChecksText] = useState('{}');
  const [initialCanvasText, setInitialCanvasText] = useState('{}');
  const [judgeRubricText, setJudgeRubricText] = useState('{}');

  const [formError, setFormError] = useState('');
  const [submitting, setSubmitting] = useState(false);

  useEffect(() => {
    if (!open || !auditId) return;
    const controller = new AbortController();
    setLoading(true);
    setLoadError('');
    setFormError('');
    setPreview(null);

    previewAuditToEvalCaseApi(auditId, { signal: controller.signal })
      .then((res) => {
        if (controller.signal.aborted) return;
        if (!res.eligible || !res.draft) {
          setPreview(res);
          setLoadError(res.reason || '该审计记录不支持直接转换为评测用例');
          return;
        }
        setPreview(res);
        const d = res.draft;
        setCaseKey(d.case_key || '');
        setSuite((d.suite as EvalSuite) || 'prod_regression');
        setTitle(d.title || '');
        setDescription(d.description || '');
        setSeverity((d.severity as EvalSeverity) || 'normal');
        setTurns(d.turns?.length ? d.turns : [{ user: '' }]);
        setCodeChecksText(JSON.stringify(d.code_checks ?? {}, null, 2));
        setInitialCanvasText(JSON.stringify(d.initial_canvas ?? {}, null, 2));
        setJudgeRubricText(JSON.stringify(d.judge_rubric ?? {}, null, 2));
      })
      .catch((err) => {
        if (!controller.signal.aborted) {
          setLoadError(err instanceof Error ? err.message : '加载脱敏回归用例预览失败');
        }
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoading(false);
      });

    return () => controller.abort();
  }, [open, auditId, reloadTick]);

  const handleConfirm = async () => {
    if (!auditId || submitting || loading) return;
    setFormError('');

    const cleanKey = caseKey.trim();
    const cleanTitle = title.trim();
    const cleanTurns = turns.filter((t) => t.user.trim().length > 0);
    if (!cleanKey) {
      setFormError('请填写合法的 case_key（小写字母/数字开头的 slug）');
      return;
    }
    if (!cleanTitle) {
      setFormError('请填写用例标题');
      return;
    }
    if (cleanTurns.length === 0) {
      setFormError('对话轮次不能为空');
      return;
    }

    let parsedChecks: Record<string, unknown>;
    let parsedCanvas: Record<string, unknown>;
    let parsedRubric: Record<string, unknown>;
    try {
      parsedChecks = JSON.parse(codeChecksText || '{}');
    } catch {
      setFormError('code_checks JSON 格式有误，请检查语法');
      return;
    }
    try {
      parsedCanvas = JSON.parse(initialCanvasText || '{}');
    } catch {
      setFormError('initial_canvas JSON 格式有误，请检查语法');
      return;
    }
    try {
      parsedRubric = JSON.parse(judgeRubricText || '{}');
    } catch {
      setFormError('judge_rubric JSON 格式有误，请检查语法');
      return;
    }

    setSubmitting(true);
    try {
      const created = await createEvalCaseFromAuditApi(auditId, {
        case_key: cleanKey,
        suite,
        title: cleanTitle,
        description: description.trim(),
        tags: preview?.draft?.tags ?? ['prod_audit'],
        severity,
        execution_mode: 'mock_media',
        default_trials: preview?.draft?.default_trials ?? 1,
        run_config: preview?.draft?.run_config ?? {},
        initial_canvas: parsedCanvas,
        turns: cleanTurns,
        lifecycle_hooks: preview?.draft?.lifecycle_hooks ?? {},
        code_checks: parsedChecks,
        judge_rubric: parsedRubric,
      });
      showToast(`已成功转入回归评测集：${created.case_key}`, 'success');
      onCreated(created);
      onClose();
    } catch (err) {
      setFormError(err instanceof Error ? err.message : '转入回归评测集失败');
    } finally {
      setSubmitting(false);
    }
  };

  const baseWarnings = preview?.warnings ?? [];
  const warningList = [
    ...(preview?.canvas_drifted_since_run &&
    !baseWarnings.some((w) => w.includes('后续编辑') || w.includes('漂移'))
      ? ['画布在本次运行后已发生过后续修改，逆推还原的初始画布可能与当时存在漂移，请重点核对下方 initial_canvas JSON。']
      : []),
    ...(preview?.is_resumed_turn &&
    !baseWarnings.some((w) => w.includes('恢复') || w.includes('续跑'))
      ? ['该记录属于审批或异步生成后的恢复轮次，请核对 turns 与前置画布状态是否完整。']
      : []),
    ...baseWarnings,
  ];

  const scrubbedItems = preview?.scrubbed_summary ?? [];

  return (
    <Dialog
      open={open}
      onClose={() => {
        if (!submitting) onClose();
      }}
      title={
        <span className="inline-flex items-center gap-2">
          <FlaskConical className="h-4 w-4 text-accent" />
          <span>转入回归评测集（两步脱敏预览）</span>
        </span>
      }
      subtitle="系统已逆推还原本次运行前的初始画布并自动剥离私有媒体链接与敏感 PII，确认无误后入库"
      maxWidthClass="max-w-[760px]"
      zIndex={LAYERS.SETTINGS}
      escapePriority={LAYERS.SETTINGS}
      disableClose={submitting}
      footer={
        <>
          <Button variant="ghost" disabled={submitting} onClick={onClose}>
            取消
          </Button>
          <Button
            variant="primary"
            loading={submitting}
            disabled={loading || Boolean(loadError) || !preview || Boolean(preview.existing_case_id)}
            icon={submitting ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : undefined}
            onClick={() => void handleConfirm()}
          >
            {preview?.existing_case_id ? '已转入回归集' : '确认加入回归集'}
          </Button>
        </>
      }
    >
      {loading ? (
        <div className="space-y-3 py-2">
          <div className="flex items-center gap-2 text-[12.5px] text-fg-muted">
            <Loader2 className="h-4 w-4 animate-spin text-accent" />
            <span>正在逆推初始画布快照并执行脱敏与断言建议…</span>
          </div>
          <Skeleton className="h-14 w-full rounded-[12px]" />
          <Skeleton className="h-24 w-full rounded-[12px]" />
          <Skeleton className="h-40 w-full rounded-[12px]" />
        </div>
      ) : loadError ? (
        <div className="rounded-[12px] border border-danger/35 bg-danger/10 p-4 text-[12.5px] text-danger">
          <div className="flex items-start gap-2">
            <AlertCircle className="mt-0.5 h-4 w-4 shrink-0" />
            <div className="min-w-0 flex-1">
              <div className="font-semibold">
                {preview?.eligible === false ? '该审计记录暂不支持直接转入' : '预览生成失败'}
              </div>
              <p className="mt-1 opacity-90">{loadError}</p>
              <div className="mt-3 flex flex-wrap items-center gap-2">
                {preview?.eligible === false &&
                  preview.suggested_agent_turn_audit_id &&
                  onSelectAuditId && (
                    <Button
                      variant="primary"
                      size="sm"
                      onClick={() => onSelectAuditId(preview.suggested_agent_turn_audit_id!)}
                    >
                      切换到主对话记录 →
                    </Button>
                  )}
                <Button
                  variant="secondary"
                  size="sm"
                  icon={<RefreshCw className="h-3.5 w-3.5" />}
                  onClick={() => setReloadTick((n) => n + 1)}
                >
                  重试
                </Button>
              </div>
            </div>
          </div>
        </div>
      ) : preview ? (
        <div className="space-y-4">
          {/* Amber Warnings */}
          {warningList.length > 0 && (
            <div
              role="alert"
              className="flex items-start gap-2.5 rounded-[12px] border border-warn/40 bg-warn/10 px-3.5 py-3 text-[12px] text-warn"
            >
              <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" />
              <div className="min-w-0 flex-1 space-y-1">
                <div className="font-semibold">还原提示与注意事项</div>
                {warningList.map((w, idx) => (
                  <div key={idx} className="leading-relaxed">
                    • {w}
                  </div>
                ))}
              </div>
            </div>
          )}

          {/* Green Privacy Scrubbed Summary Chips */}
          <div className="rounded-[12px] border border-ok/30 bg-ok/8 px-3.5 py-2.5">
            <div className="flex items-center gap-1.5 text-[12px] font-semibold text-ok">
              <ShieldCheck className="h-4 w-4 shrink-0" />
              <span>自动脱敏与隐私清洗摘要</span>
            </div>
            <div className="mt-2 flex flex-wrap gap-1.5">
              {scrubbedItems.length > 0 ? (
                scrubbedItems.map((item, idx) => (
                  <Badge key={idx} tone="ok">
                    <CheckCircle2 className="h-3 w-3" />
                    <span>{item}</span>
                  </Badge>
                ))
              ) : (
                <Badge tone="ok">
                  <CheckCircle2 className="h-3 w-3" />
                  <span>未检测到明文凭证、私有签名链接或敏感 PII</span>
                </Badge>
              )}
            </div>
          </div>

          {formError && (
            <div className="flex items-start gap-2 rounded-[10px] border border-danger/35 bg-danger/10 px-3 py-2 text-[12px] text-danger">
              <AlertCircle className="mt-0.5 h-4 w-4 shrink-0" />
              <span className="whitespace-pre-wrap break-words">{formError}</span>
            </div>
          )}

          {/* Core Editable Metadata */}
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <div>
              <label className="mb-1 block text-[12px] font-medium text-fg-muted">
                case_key <span className="text-danger">*</span>
              </label>
              <Input
                value={caseKey}
                onChange={(e) => setCaseKey(e.target.value)}
                className="font-mono text-[12px]"
              />
            </div>
            <div>
              <label className="mb-1 block text-[12px] font-medium text-fg-muted">目标套件</label>
              <select
                value={suite}
                onChange={(e) => setSuite(e.target.value as EvalSuite)}
                className={SELECT_CLS}
              >
                {SUITE_OPTIONS.map((opt) => (
                  <option key={opt.value} value={opt.value}>
                    {opt.label}
                  </option>
                ))}
              </select>
            </div>
          </div>

          <div className="grid grid-cols-1 gap-3 sm:grid-cols-[minmax(0,1fr)_150px]">
            <div>
              <label className="mb-1 block text-[12px] font-medium text-fg-muted">
                用例标题 <span className="text-danger">*</span>
              </label>
              <Input value={title} onChange={(e) => setTitle(e.target.value)} />
            </div>
            <div>
              <label className="mb-1 block text-[12px] font-medium text-fg-muted">严重等级</label>
              <select
                value={severity}
                onChange={(e) => setSeverity(e.target.value as EvalSeverity)}
                className={SELECT_CLS}
              >
                <option value="critical">critical</option>
                <option value="high">high</option>
                <option value="normal">normal</option>
                <option value="low">low</option>
              </select>
            </div>
          </div>

          {/* Turns Editor */}
          <div className="space-y-2">
            <label className="block text-[12px] font-medium text-fg-muted">
              用户对话轮次 (turns，已脱敏)
            </label>
            {turns.map((turn, idx) => (
              <Textarea
                key={idx}
                rows={3}
                value={turn.user}
                onChange={(e) =>
                  setTurns((prev) =>
                    prev.map((item, i) => (i === idx ? { ...item, user: e.target.value } : item)),
                  )
                }
              />
            ))}
          </div>

          {/* Code Checks & Initial Canvas JSON */}
          <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
            <div>
              <label className="mb-1 block text-[12px] font-medium text-fg-muted">
                推荐代码断言 (code_checks JSON)
              </label>
              <Textarea
                rows={8}
                spellCheck={false}
                value={codeChecksText}
                onChange={(e) => setCodeChecksText(e.target.value)}
                className="font-mono text-[11.5px]"
              />
            </div>
            <div>
              <label className="mb-1 block text-[12px] font-medium text-fg-muted">
                还原后的初始画布 (initial_canvas JSON)
              </label>
              <Textarea
                rows={8}
                spellCheck={false}
                value={initialCanvasText}
                onChange={(e) => setInitialCanvasText(e.target.value)}
                className="font-mono text-[11.5px]"
              />
            </div>
          </div>

          <div>
            <label className="mb-1 block text-[12px] font-medium text-fg-muted">
              L2 裁判评分细则 (judge_rubric JSON，可选)
            </label>
            <Textarea
              rows={4}
              spellCheck={false}
              value={judgeRubricText}
              onChange={(e) => setJudgeRubricText(e.target.value)}
              className="font-mono text-[11.5px]"
            />
          </div>
        </div>
      ) : null}
    </Dialog>
  );
}

export default AuditToEvalCaseModal;
