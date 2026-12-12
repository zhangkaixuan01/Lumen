import {
  type CSSProperties,
  type ReactNode,
  useCallback,
  useEffect,
  useMemo,
  useState,
} from 'react';
import {
  AlertCircle,
  AlertTriangle,
  ArrowRight,
  CheckCircle2,
  Eye,
  EyeOff,
  FlaskConical,
  Globe,
  KeyRound,
  Loader2,
  RefreshCw,
  RotateCcw,
  ShieldCheck,
  Sliders,
  XCircle,
} from 'lucide-react';
import {
  type EvalConnectivityCheckResponse,
  type EvalEndpointKey,
  type EvalSecretKey,
  type EvalSettingSource,
  type EvalSettingsCheckPayload,
  type EvalSettingsResponse,
  type EvalSettingsUpdatePayload,
  checkEvalSettingsConnectivityApi,
  fetchEvalSettingsApi,
  updateEvalSettingsApi,
} from '@/api/adminEvals';
import { Badge, Button, Input } from '@/components/ui';
import { useCanvasStore } from '@/store/useCanvasStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';

const PANEL_CLS = 'rounded-[16px] border border-line bg-panel p-5 shadow-lm-sm sm:p-6';

interface SecretFieldMeta {
  key: EvalSecretKey;
  title: string;
  subtitle: string;
  placeholder: string;
}

const EVAL_SECRET_META: readonly SecretFieldMeta[] = [
  {
    key: 'eval_deepseek_api_key',
    title: 'DeepSeek 评测 Key',
    subtitle: '用于 deepseek:* 候选模型与默认裁判（不与个人 BYOK 混用）',
    placeholder: '粘贴评测专用 DeepSeek API Key (sk-...)',
  },
  {
    key: 'eval_volcengine_ark_api_key',
    title: '火山方舟 Ark 评测 Key',
    subtitle: '用于 volcengine:* 候选模型、跨模型裁判与视觉理解',
    placeholder: '粘贴评测专用火山方舟 API Key',
  },
  {
    key: 'eval_openai_api_key',
    title: 'OpenAI / 兼容网关评测 Key',
    subtitle: '用于 openai:* 跨模型裁判（如 GPT-4.1 / Claude / Gemini 代理）',
    placeholder: '粘贴 OpenAI 或兼容网关 API Key (sk-...)',
  },
  {
    key: 'eval_dashscope_api_key',
    title: '阿里云百炼 DashScope 评测 Key',
    subtitle: '用于 dashscope:* 通义 / HappyWan 评测模型',
    placeholder: '粘贴阿里云百炼 API Key (sk-...)',
  },
  {
    key: 'eval_volcengine_speech_api_key',
    title: '火山语音评测 Key',
    subtitle: '用于音频合成与 Phase 3 Live-Media 评测预留',
    placeholder: '粘贴火山语音服务 API Key',
  },
];

function SourceBadge({
  source,
  pendingClear,
  decryptionError,
}: {
  source: EvalSettingSource | undefined;
  pendingClear?: boolean;
  decryptionError?: boolean;
}) {
  if (pendingClear) {
    return <Badge tone="warn">待清除（回落 .env）</Badge>;
  }
  if (decryptionError || source === 'decryption_error') {
    return <Badge tone="warn">密钥需重配</Badge>;
  }
  if (source === 'admin_db') {
    return <Badge tone="ok">管理后台</Badge>;
  }
  if (source === 'env') {
    return <Badge tone="info">.env</Badge>;
  }
  return <Badge tone="neutral">未配置</Badge>;
}

function FieldLabelRow({
  label,
  meta,
  hint,
  children,
}: {
  label: ReactNode;
  meta?: ReactNode;
  hint?: ReactNode;
  children: ReactNode;
}) {
  return (
    <div>
      <div className="mb-1.5 flex items-center justify-between gap-2">
        <span className="text-[12px] font-medium text-fg-muted">{label}</span>
        {meta && <span className="text-[11px] text-fg-faint">{meta}</span>}
      </div>
      {children}
      {hint && <div className="mt-1.5 text-[11.5px] leading-relaxed text-fg-faint">{hint}</div>}
    </div>
  );
}

interface DefaultsDraft {
  default_candidate_model: string;
  default_judge_model: string;
  default_concurrency: string;
  max_cost_cny_per_run: string;
  max_total_tokens_per_run: string;
  trial_timeout_sec: string;
  judge_timeout_sec: string;
}

export interface EvalSettingsSectionProps {
  registerSave: (fn: (() => Promise<void>) | null) => void;
  onDirtyChange: (dirty: boolean) => void;
  onSubmitEnter: () => void;
  closeModal: (opts?: { keepPendingByok?: boolean }) => void;
}

export function EvalSettingsSection({
  registerSave,
  onDirtyChange,
  onSubmitEnter,
  closeModal,
}: EvalSettingsSectionProps) {
  const enterAdminEvals = useCanvasStore((s) => s.enterAdminEvals);
  const showToast = useRuntimeStore((s) => s.showToast);

  const [data, setData] = useState<EvalSettingsResponse | null>(null);
  const [loadError, setLoadError] = useState('');
  const [reloadTick, setReloadTick] = useState(0);

  const [secretDrafts, setSecretDrafts] = useState<Partial<Record<EvalSecretKey, string>>>({});
  const [clearedSecrets, setClearedSecrets] = useState<Set<EvalSecretKey>>(new Set());
  const [revealedSecrets, setRevealedSecrets] = useState<Set<EvalSecretKey>>(new Set());

  const [endpointDrafts, setEndpointDrafts] = useState<Record<EvalEndpointKey, string>>({
    eval_openai_base_url: '',
    eval_dashscope_endpoint: '',
  });
  const [clearedEndpoints, setClearedEndpoints] = useState<Set<EvalEndpointKey>>(new Set());

  const [defaultsDraft, setDefaultsDraft] = useState<DefaultsDraft>({
    default_candidate_model: 'deepseek:deepseek-flash',
    default_judge_model: 'deepseek:deepseek-flash',
    default_concurrency: '4',
    max_cost_cny_per_run: '20',
    max_total_tokens_per_run: '2000000',
    trial_timeout_sec: '180',
    judge_timeout_sec: '60',
  });

  const [checkLoading, setCheckLoading] = useState(false);
  const [checkError, setCheckError] = useState('');
  const [checkResult, setCheckResult] = useState<EvalConnectivityCheckResponse | null>(null);
  const [guardrailError, setGuardrailError] = useState('');

  const applyLoaded = useCallback((res: EvalSettingsResponse) => {
    setData(res);
    setSecretDrafts({});
    setClearedSecrets(new Set());
    setEndpointDrafts({
      eval_openai_base_url: res.endpoints?.eval_openai_base_url?.value ?? '',
      eval_dashscope_endpoint: res.endpoints?.eval_dashscope_endpoint?.value ?? '',
    });
    setClearedEndpoints(new Set());
    setDefaultsDraft({
      default_candidate_model: res.defaults?.default_candidate_model ?? 'deepseek:deepseek-flash',
      default_judge_model: res.defaults?.default_judge_model ?? 'deepseek:deepseek-flash',
      default_concurrency: String(res.defaults?.default_concurrency ?? 4),
      max_cost_cny_per_run: String(res.defaults?.max_cost_cny_per_run ?? 20),
      max_total_tokens_per_run: String(res.defaults?.max_total_tokens_per_run ?? 2_000_000),
      trial_timeout_sec: String(res.defaults?.trial_timeout_sec ?? 180),
      judge_timeout_sec: String(res.defaults?.judge_timeout_sec ?? 60),
    });
    setGuardrailError('');
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    setLoadError('');
    fetchEvalSettingsApi({ signal: controller.signal })
      .then((res) => {
        if (!controller.signal.aborted) applyLoaded(res);
      })
      .catch((err) => {
        if (!controller.signal.aborted) {
          setLoadError(err instanceof Error ? err.message : '加载评测配置失败');
        }
      });
    return () => controller.abort();
  }, [applyLoaded, reloadTick]);

  const buildUpdateResult = useCallback((): {
    patch: EvalSettingsUpdatePayload;
    validationError: string;
    hasNumericChange: boolean;
  } => {
    const patch: EvalSettingsUpdatePayload = {};
    let validationError = '';
    let hasNumericChange = false;

    for (const meta of EVAL_SECRET_META) {
      const k = meta.key;
      const draft = (secretDrafts[k] ?? '').trim();
      if (clearedSecrets.has(k)) {
        patch[k] = '';
      } else if (draft) {
        patch[k] = draft;
      }
    }

    if (data) {
      const epKeys: EvalEndpointKey[] = ['eval_openai_base_url', 'eval_dashscope_endpoint'];
      for (const ek of epKeys) {
        if (clearedEndpoints.has(ek)) {
          patch[ek] = '';
        } else {
          const curVal = (endpointDrafts[ek] ?? '').trim();
          const savedVal = (data.endpoints?.[ek]?.value ?? '').trim();
          if (curVal !== savedVal) {
            patch[ek] = curVal;
          }
        }
      }

      const d = data.defaults;
      if (defaultsDraft.default_candidate_model.trim() !== (d?.default_candidate_model ?? '')) {
        patch.default_candidate_model = defaultsDraft.default_candidate_model.trim();
      }
      if (defaultsDraft.default_judge_model.trim() !== (d?.default_judge_model ?? '')) {
        patch.default_judge_model = defaultsDraft.default_judge_model.trim();
      }

      const parseNumericField = (
        raw: string,
        savedDefault: number,
        label: string,
      ): { changed: boolean; value?: number | null } => {
        const trimmed = raw.trim();
        if (trimmed === String(savedDefault)) return { changed: false };
        hasNumericChange = true;
        if (trimmed === '') return { changed: true, value: null };
        const parsed = Number(trimmed);
        if (!Number.isFinite(parsed)) {
          if (!validationError) {
            validationError = `「${label}」请输入有效的数字`;
          }
          return { changed: false };
        }
        return { changed: true, value: parsed };
      };

      const concurrencyRes = parseNumericField(
        defaultsDraft.default_concurrency,
        d?.default_concurrency ?? 4,
        '默认并发度',
      );
      if (concurrencyRes.changed) patch.default_concurrency = concurrencyRes.value;

      const maxCostRes = parseNumericField(
        defaultsDraft.max_cost_cny_per_run,
        d?.max_cost_cny_per_run ?? 20,
        '单次费用上限 (¥)',
      );
      if (maxCostRes.changed) patch.max_cost_cny_per_run = maxCostRes.value;

      const maxTokensRes = parseNumericField(
        defaultsDraft.max_total_tokens_per_run,
        d?.max_total_tokens_per_run ?? 2_000_000,
        'Token 上限',
      );
      if (maxTokensRes.changed) patch.max_total_tokens_per_run = maxTokensRes.value;

      const trialTimeoutRes = parseNumericField(
        defaultsDraft.trial_timeout_sec,
        d?.trial_timeout_sec ?? 180,
        'Trial 超时 (秒)',
      );
      if (trialTimeoutRes.changed) patch.trial_timeout_sec = trialTimeoutRes.value;

      const judgeTimeoutRes = parseNumericField(
        defaultsDraft.judge_timeout_sec,
        d?.judge_timeout_sec ?? 60,
        '裁判超时 (秒)',
      );
      if (judgeTimeoutRes.changed) patch.judge_timeout_sec = judgeTimeoutRes.value;
    }

    return { patch, validationError, hasNumericChange };
  }, [data, secretDrafts, clearedSecrets, endpointDrafts, clearedEndpoints, defaultsDraft]);

  const updatePreview = useMemo(() => buildUpdateResult(), [buildUpdateResult]);

  const isDirty = useMemo(() => {
    if (!data) return false;
    return Object.keys(updatePreview.patch).length > 0 || updatePreview.hasNumericChange;
  }, [data, updatePreview]);

  useEffect(() => {
    onDirtyChange(isDirty);
    return () => onDirtyChange(false);
  }, [isDirty, onDirtyChange]);

  const save = useCallback(async () => {
    const { patch, validationError } = buildUpdateResult();
    if (validationError) {
      setGuardrailError(validationError);
      throw new Error(validationError);
    }
    setGuardrailError('');
    if (Object.keys(patch).length === 0) return;
    const next = await updateEvalSettingsApi(patch);
    applyLoaded(next);
    setCheckResult(null);
    setCheckError('');
    if (typeof window !== 'undefined') {
      window.dispatchEvent(new CustomEvent('lumen:eval-settings-updated', { detail: next }));
    }
    showToast('评测配置已加密保存', 'success');
  }, [buildUpdateResult, applyLoaded, showToast]);

  const canSave = Boolean(data) && !loadError;

  useEffect(() => {
    if (!canSave) {
      registerSave(null);
      return;
    }
    registerSave(save);
    return () => registerSave(null);
  }, [canSave, registerSave, save]);

  const handleTestConnectivity = async () => {
    if (checkLoading) return;
    const { patch, validationError } = buildUpdateResult();
    if (validationError) {
      setGuardrailError(validationError);
      setCheckError(validationError);
      return;
    }
    setGuardrailError('');
    setCheckLoading(true);
    setCheckError('');
    try {
      const draftPayload: EvalSettingsCheckPayload = {
        ...patch,
        default_candidate_model: defaultsDraft.default_candidate_model.trim() || undefined,
        default_judge_model: defaultsDraft.default_judge_model.trim() || undefined,
      };
      const res = await checkEvalSettingsConnectivityApi(draftPayload);
      setCheckResult(res);
    } catch (err) {
      setCheckResult(null);
      setCheckError(err instanceof Error ? err.message : '连通性检测失败');
    } finally {
      setCheckLoading(false);
    }
  };

  const toggleSecretSet = (
    setter: (fn: (prev: Set<EvalSecretKey>) => Set<EvalSecretKey>) => void,
    key: EvalSecretKey,
    on: boolean,
  ) =>
    setter((prev) => {
      const next = new Set(prev);
      if (on) next.add(key);
      else next.delete(key);
      return next;
    });

  const toggleEndpointSet = (key: EvalEndpointKey, on: boolean) =>
    setClearedEndpoints((prev) => {
      const next = new Set(prev);
      if (on) next.add(key);
      else next.delete(key);
      return next;
    });

  if (loadError) {
    return (
      <div
        className={`${PANEL_CLS} flex flex-wrap items-center justify-between gap-3 text-[13px] text-danger`}
      >
        <div className="flex min-w-0 items-center gap-2">
          <AlertCircle className="h-4 w-4 shrink-0" />
          <span className="break-words">{loadError}</span>
        </div>
        <Button
          variant="secondary"
          size="sm"
          icon={<RefreshCw className="h-3.5 w-3.5" />}
          onClick={() => {
            setData(null);
            setLoadError('');
            setReloadTick((n) => n + 1);
          }}
        >
          重试
        </Button>
      </div>
    );
  }

  if (!data) {
    return (
      <div className={`${PANEL_CLS} flex items-center justify-center py-16 text-fg-faint`}>
        <Loader2 className="h-5 w-5 animate-spin" />
      </div>
    );
  }

  const supportsWebkitTextSecurity =
    typeof document !== 'undefined' && 'WebkitTextSecurity' in document.documentElement.style;

  const decryptionErrors = data.decryption_error_keys ?? [];

  return (
    <div className="space-y-4">
      {/* Top Hero Banner + Quick Action */}
      <div className={`${PANEL_CLS} flex flex-wrap items-center justify-between gap-4`}>
        <div className="flex min-w-0 items-start gap-3">
          <span className="mt-0.5 inline-flex h-9 w-9 shrink-0 items-center justify-center rounded-[12px] border border-line bg-control text-accent">
            <FlaskConical className="h-4 w-4" />
          </span>
          <div className="min-w-0">
            <div className="flex flex-wrap items-center gap-2">
              <h3 className="text-[14px] font-semibold text-fg">评测专用密钥与护栏（仅超管）</h3>
              <Badge tone={data.agent_ready ? 'ok' : 'warn'}>
                候选模型{data.agent_ready ? '已就绪' : '未就绪'}
              </Badge>
              <Badge tone={data.judge_ready ? 'ok' : 'neutral'}>
                裁判模型{data.judge_ready ? '已就绪' : '未就绪'}
              </Badge>
            </div>
            <p className="mt-1 text-[12px] leading-relaxed text-fg-faint">
              优先级为 <span className="font-medium text-fg-muted">管理后台加密存储 &gt; .env 专用 EVAL_* &gt; 未配置</span>，与个人 BYOK 密钥完全物理隔离。
            </p>
          </div>
        </div>

        <div className="flex shrink-0 flex-wrap items-center gap-2">
          <Button
            variant="secondary"
            size="sm"
            loading={checkLoading}
            icon={<RefreshCw className="h-3.5 w-3.5" />}
            onClick={() => void handleTestConnectivity()}
          >
            测试连通性
          </Button>
          <Button
            variant="primary"
            size="sm"
            onClick={() => {
              closeModal();
              enterAdminEvals();
            }}
          >
            <span>前往 Agent 评测中心</span>
            <ArrowRight className="h-3.5 w-3.5" />
          </Button>
        </div>
      </div>

      {/* Decryption Error Warning Banner */}
      {decryptionErrors.length > 0 && (
        <div
          role="alert"
          className="flex items-start gap-2.5 rounded-[14px] border border-warn/35 bg-warn/10 px-4 py-3 text-[12.5px] text-warn"
        >
          <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" />
          <div className="min-w-0 flex-1 leading-relaxed">
            <div className="font-semibold">检测到加密密钥无法解密（可能已轮换服务端主密钥）</div>
            <p className="mt-0.5 opacity-90">
              受影响字段：<span className="font-mono">{decryptionErrors.join(', ')}</span>
              。请重新粘贴对应密钥保存，或点击「清除并回落 .env」以移除损坏密文。未编辑的字段不会被静默覆盖。
            </p>
          </div>
        </div>
      )}

      {/* Connectivity Probe Feedback */}
      {checkError && (
        <div className="flex items-center gap-2 rounded-[14px] border border-danger/30 bg-danger/10 px-4 py-3 text-[12.5px] text-danger">
          <AlertCircle className="h-4 w-4 shrink-0" />
          <span>{checkError}</span>
        </div>
      )}

      {!checkError && checkResult && (
        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
          {(
            [
              { label: 'Candidate 候选模型', res: checkResult.candidate },
              { label: 'Judge 裁判模型', res: checkResult.judge },
            ] as const
          ).map(({ label, res }) => (
            <div
              key={label}
              className={`rounded-[14px] border px-4 py-3 text-[12px] ${
                res.ok
                  ? 'border-ok/30 bg-ok/8 text-fg'
                  : 'border-danger/30 bg-danger/8 text-danger'
              }`}
            >
              <div className="flex items-center justify-between gap-2">
                <div className="flex items-center gap-1.5 font-semibold">
                  {res.ok ? (
                    <CheckCircle2 className="h-3.5 w-3.5 text-ok" />
                  ) : (
                    <XCircle className="h-3.5 w-3.5 text-danger" />
                  )}
                  <span>{label}</span>
                </div>
                <span className="font-mono text-[11px] text-fg-faint tabular-nums">
                  {res.latency_ms}ms
                </span>
              </div>
              <div className="mt-1 truncate font-mono text-[11.5px] text-fg-muted">
                {res.model || res.provider}
              </div>
              {res.error ? (
                <div className="mt-1.5 text-[11.5px] leading-relaxed text-danger">{res.error}</div>
              ) : (
                <div className="mt-1 text-[11.5px] text-ok">连通性正常，凭据有效</div>
              )}
            </div>
          ))}
        </div>
      )}

      {/* 1. Dedicated Eval API Keys */}
      <div className={PANEL_CLS}>
        <div className="mb-4 flex items-center gap-2">
          <KeyRound className="h-4 w-4 text-fg-muted" />
          <h4 className="text-[13.5px] font-semibold text-fg">评测专用 API 密钥</h4>
          <span className="text-[11.5px] text-fg-faint">Fernet 加密落库，不向浏览器回显明文</span>
        </div>

        <div className="space-y-4">
          {EVAL_SECRET_META.map((meta) => {
            const st = data.fields?.[meta.key];
            const draftVal = secretDrafts[meta.key] ?? '';
            const isCleared = clearedSecrets.has(meta.key);
            const isRevealed = revealedSecrets.has(meta.key);
            const hasDecErr = Boolean(st?.decryption_error) || decryptionErrors.includes(meta.key);
            const canClearToEnv =
              !isCleared && (st?.source === 'admin_db' || hasDecErr || Boolean(draftVal));

            return (
              <div
                key={meta.key}
                className="rounded-[12px] border border-line bg-control/35 p-3.5"
              >
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="min-w-0">
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="text-[13px] font-medium text-fg">{meta.title}</span>
                      <SourceBadge
                        source={st?.source}
                        pendingClear={isCleared}
                        decryptionError={hasDecErr}
                      />
                    </div>
                    <div className="mt-0.5 text-[11.5px] text-fg-faint">{meta.subtitle}</div>
                  </div>

                  {isCleared ? (
                    <button
                      type="button"
                      onClick={() => toggleSecretSet(setClearedSecrets, meta.key, false)}
                      className="inline-flex items-center gap-1 rounded-[7px] px-2 py-1 text-[11.5px] font-medium text-accent hover:bg-accent-soft cursor-pointer"
                    >
                      <RotateCcw className="h-3 w-3" />
                      <span>撤销清除</span>
                    </button>
                  ) : canClearToEnv ? (
                    <button
                      type="button"
                      onClick={() => {
                        if (st?.source === 'admin_db' || hasDecErr) {
                          toggleSecretSet(setClearedSecrets, meta.key, true);
                        }
                        setSecretDrafts((prev) => ({ ...prev, [meta.key]: '' }));
                      }}
                      className="inline-flex items-center gap-1 rounded-[7px] border border-line bg-panel px-2.5 py-1 text-[11.5px] font-medium text-fg-muted hover:border-danger/40 hover:text-danger cursor-pointer"
                    >
                      <span>{st?.source === 'admin_db' || hasDecErr ? '清除并回落 .env' : '清空输入'}</span>
                    </button>
                  ) : null}
                </div>

                <div className="relative mt-2.5">
                  <input
                    type={!isRevealed && draftVal && !supportsWebkitTextSecurity ? 'password' : 'text'}
                    name={`lumen_eval_secret_${meta.key}`}
                    autoComplete="off"
                    style={
                      !isRevealed && draftVal && supportsWebkitTextSecurity
                        ? ({ WebkitTextSecurity: 'disc' } as CSSProperties)
                        : undefined
                    }
                    data-1p-ignore="true"
                    data-lpignore="true"
                    spellCheck={false}
                    value={draftVal}
                    onKeyDown={(e) => {
                      if (e.key === 'Enter' && !e.nativeEvent.isComposing) {
                        e.preventDefault();
                        onSubmitEnter();
                      }
                    }}
                    onChange={(e) => {
                      setSecretDrafts((prev) => ({ ...prev, [meta.key]: e.target.value }));
                      if (isCleared) toggleSecretSet(setClearedSecrets, meta.key, false);
                    }}
                    placeholder={
                      isCleared
                        ? '保存后将删除后台密钥并回落到 .env 配置'
                        : hasDecErr
                          ? '当前密文无法解密，请重新粘贴新 Key 或清除回落 .env'
                          : st?.configured
                            ? `当前已生效 ${st.value}（留空保持不变）`
                            : meta.placeholder
                    }
                    className={`h-8 w-full rounded-[8px] border bg-panel pr-8 pl-3 font-mono text-[12px] text-fg outline-none transition-colors placeholder:font-sans placeholder:text-fg-faint focus:border-accent focus:ring-2 focus:ring-accent-ring ${
                      hasDecErr && !draftVal && !isCleared ? 'border-warn/60' : 'border-line'
                    }`}
                  />
                  <button
                    type="button"
                    title={isRevealed ? '隐藏密钥' : '显示密钥'}
                    aria-label={isRevealed ? '隐藏密钥' : '显示密钥'}
                    onClick={() => toggleSecretSet(setRevealedSecrets, meta.key, !isRevealed)}
                    className="absolute top-1/2 right-1.5 -translate-y-1/2 rounded-[6px] p-1 text-fg-faint hover:bg-hover hover:text-fg cursor-pointer"
                  >
                    {isRevealed ? <EyeOff className="h-3.5 w-3.5" /> : <Eye className="h-3.5 w-3.5" />}
                  </button>
                </div>
              </div>
            );
          })}
        </div>
      </div>

      {/* 2. Custom Endpoints */}
      <div className={PANEL_CLS}>
        <div className="mb-4 flex items-center justify-between gap-2">
          <div className="flex items-center gap-2">
            <Globe className="h-4 w-4 text-fg-muted" />
            <h4 className="text-[13.5px] font-semibold text-fg">自定义模型端点</h4>
          </div>
          <span className="inline-flex items-center gap-1 text-[11px] text-fg-faint">
            <ShieldCheck className="h-3 w-3 text-ok" />
            <span>启用反 SSRF 域名解析校验</span>
          </span>
        </div>

        <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
          {(
            [
              {
                key: 'eval_openai_base_url' as EvalEndpointKey,
                label: 'OpenAI 兼容 Base URL',
                placeholder: 'https://api.openai.com/v1',
                hint: '留空默认 https://api.openai.com/v1；生产环境强制 https 且拦截内网/元数据 IP。',
              },
              {
                key: 'eval_dashscope_endpoint' as EvalEndpointKey,
                label: '阿里云百炼专属端点 / 业务空间 ID',
                placeholder: '如 llm-xxxx 或 https://{WorkspaceId}.cn-beijing.maas.aliyuncs.com',
                hint: '与百炼评测 Key 配套使用，支持业务空间 ID 或完整 https 域名。',
              },
            ] as const
          ).map((item) => {
            const st = data.endpoints?.[item.key];
            const isCleared = clearedEndpoints.has(item.key);
            return (
              <FieldLabelRow
                key={item.key}
                label={
                  <span className="inline-flex items-center gap-1.5">
                    <span>{item.label}</span>
                    <SourceBadge source={st?.source} pendingClear={isCleared} />
                  </span>
                }
                meta={
                  isCleared ? (
                    <button
                      type="button"
                      onClick={() => {
                        toggleEndpointSet(item.key, false);
                        setEndpointDrafts((prev) => ({ ...prev, [item.key]: st?.value ?? '' }));
                      }}
                      className="text-accent hover:underline cursor-pointer"
                    >
                      撤销清除
                    </button>
                  ) : st?.source === 'admin_db' ? (
                    <button
                      type="button"
                      onClick={() => {
                        toggleEndpointSet(item.key, true);
                        setEndpointDrafts((prev) => ({ ...prev, [item.key]: '' }));
                      }}
                      className="text-fg-muted hover:text-danger cursor-pointer"
                    >
                      清除并回落 .env
                    </button>
                  ) : undefined
                }
                hint={item.hint}
              >
                <Input
                  value={endpointDrafts[item.key]}
                  spellCheck={false}
                  placeholder={isCleared ? '保存后将清除并回落 .env' : item.placeholder}
                  className="font-mono text-[12px]"
                  onKeyDown={(e) => {
                    if (e.key === 'Enter' && !e.nativeEvent.isComposing) {
                      e.preventDefault();
                      onSubmitEnter();
                    }
                  }}
                  onChange={(e) => {
                    setEndpointDrafts((prev) => ({ ...prev, [item.key]: e.target.value }));
                    if (isCleared) toggleEndpointSet(item.key, false);
                  }}
                />
              </FieldLabelRow>
            );
          })}
        </div>
      </div>

      {/* 3. Execution Defaults & Budget Guardrails */}
      <div className={PANEL_CLS}>
        <div className="mb-4 flex items-center gap-2">
          <Sliders className="h-4 w-4 text-fg-muted" />
          <h4 className="text-[13.5px] font-semibold text-fg">默认模型与熔断护栏</h4>
        </div>

        <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
          <FieldLabelRow
            label="默认候选模型 (default_candidate_model)"
            hint="格式为 <provider>:<model_id>，如 deepseek:deepseek-flash 或 openai:gpt-4.1"
          >
            <Input
              value={defaultsDraft.default_candidate_model}
              spellCheck={false}
              className="font-mono text-[12px]"
              onChange={(e) =>
                setDefaultsDraft((prev) => ({ ...prev, default_candidate_model: e.target.value }))
              }
            />
          </FieldLabelRow>

          <FieldLabelRow
            label="默认裁判模型 (default_judge_model)"
            hint="建议配置与候选模型不同系列的强模型以减少同源偏见，如 openai:gpt-4.1-mini"
          >
            <Input
              value={defaultsDraft.default_judge_model}
              spellCheck={false}
              className="font-mono text-[12px]"
              onChange={(e) =>
                setDefaultsDraft((prev) => ({ ...prev, default_judge_model: e.target.value }))
              }
            />
          </FieldLabelRow>
        </div>

        <div className="mt-4 grid grid-cols-2 gap-4 sm:grid-cols-3 md:grid-cols-5">
          <FieldLabelRow label="默认并发度" hint="1 ~ 16">
            <Input
              type="number"
              min={1}
              max={16}
              value={defaultsDraft.default_concurrency}
              className="font-mono text-[12px] tabular-nums"
              onChange={(e) => {
                setGuardrailError('');
                setDefaultsDraft((prev) => ({ ...prev, default_concurrency: e.target.value }));
              }}
            />
          </FieldLabelRow>

          <FieldLabelRow label="单次费用上限 (¥)" hint="触发 budget_stopped">
            <Input
              type="number"
              min={0.1}
              max={10000}
              step={0.5}
              value={defaultsDraft.max_cost_cny_per_run}
              className="font-mono text-[12px] tabular-nums"
              onChange={(e) => {
                setGuardrailError('');
                setDefaultsDraft((prev) => ({ ...prev, max_cost_cny_per_run: e.target.value }));
              }}
            />
          </FieldLabelRow>

          <FieldLabelRow label="Token 上限" hint="二级安全熔断">
            <Input
              type="number"
              min={1000}
              max={100000000}
              step={100000}
              value={defaultsDraft.max_total_tokens_per_run}
              className="font-mono text-[12px] tabular-nums"
              onChange={(e) => {
                setGuardrailError('');
                setDefaultsDraft((prev) => ({
                  ...prev,
                  max_total_tokens_per_run: e.target.value,
                }));
              }}
            />
          </FieldLabelRow>

          <FieldLabelRow label="Trial 超时 (秒)" hint="10 ~ 1800">
            <Input
              type="number"
              min={10}
              max={1800}
              value={defaultsDraft.trial_timeout_sec}
              className="font-mono text-[12px] tabular-nums"
              onChange={(e) => {
                setGuardrailError('');
                setDefaultsDraft((prev) => ({ ...prev, trial_timeout_sec: e.target.value }));
              }}
            />
          </FieldLabelRow>

          <FieldLabelRow label="裁判超时 (秒)" hint="5 ~ 600">
            <Input
              type="number"
              min={5}
              max={600}
              value={defaultsDraft.judge_timeout_sec}
              className="font-mono text-[12px] tabular-nums"
              onChange={(e) => {
                setGuardrailError('');
                setDefaultsDraft((prev) => ({ ...prev, judge_timeout_sec: e.target.value }));
              }}
            />
          </FieldLabelRow>
        </div>

        {(guardrailError || updatePreview.validationError) && (
          <div
            role="alert"
            className="mt-3 flex items-center gap-2 rounded-[10px] border border-danger/30 bg-danger/10 px-3 py-2 text-[12px] text-danger"
          >
            <AlertCircle className="h-3.5 w-3.5 shrink-0" />
            <span>{guardrailError || updatePreview.validationError}</span>
          </div>
        )}
      </div>
    </div>
  );
}

export default EvalSettingsSection;
