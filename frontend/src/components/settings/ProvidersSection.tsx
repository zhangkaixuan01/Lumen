import { type CSSProperties, useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  AlertCircle,
  ArrowRight,
  BarChart3,
  Check,
  ChevronDown,
  ChevronUp,
  Copy,
  ExternalLink,
  Eye,
  EyeOff,
  KeyRound,
  Loader2,
  Mic,
  Pause,
  Play,
  RefreshCw,
  Trash2,
} from 'lucide-react';
import {
  checkKlingConnectionApi,
  checkMinimaxConnectionApi,
  type KlingCheckResult,
  type MinimaxCheckResult,
} from '@/api/settings';
import { deleteVoiceCloneApi, listVoiceClonesApi, type VoiceCloneRecord } from '@/api/voiceClones';
import {
  type AgentModelSpec,
  DEFAULT_AGENT_MODEL,
  isAgentProviderConfigured,
  isVolcengineAgentModel,
} from '@/config/agentPreferences';
import { getShortNodeModelLabel, isVolcengineIcl20Model } from '@/config/models';
import {
  Badge,
  Button,
  HelpTip,
  IconButton,
  SegmentedControl,
  type SegmentedOption,
} from '@/components/ui';
import {
  checkDashScopeConnectionApi,
  checkVolcengineModelsApi,
  type DashScopeCheckResult,
  type DeepSeekBalanceData,
  fetchDeepSeekBalanceApi,
  fetchProviderSettingsApi,
  mapProviderSettingsToRuntimeStatus,
  type ProviderSettingKey,
  type ProviderSettingsData,
  updateProviderSettingsApi,
  type VolcengineModelCheckResult,
} from '@/lib/api';
import { useCanvasStore } from '@/store/useCanvasStore';
import { usePreferencesStore } from '@/store/usePreferencesStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import { PANEL_CLS, FieldBlock } from './SettingsFields';

/* ==========================================================================
   Section 4: 模型服务 (BYOK Dashboard Cards)
   ========================================================================== */
interface ProviderFieldMeta {
  key: ProviderSettingKey;
  title: string;
  subtitle: string;
  tip?: string;
  placeholder: string;
  apiKeyUrl: string;
  apiKeyLinkLabel: string;
  secondaryUrl?: string;
  secondaryLinkLabel?: string;
}

const PROVIDER_FIELDS: readonly ProviderFieldMeta[] = [
  {
    key: 'deepseek_api_key',
    title: 'DeepSeek',
    subtitle: 'Agent 推理与规划主脑（Flash / V4 Pro）',
    placeholder: '粘贴 DeepSeek API Key (sk-...)',
    apiKeyUrl: 'https://platform.deepseek.com/api_keys',
    apiKeyLinkLabel: '获取 Key',
  },
  {
    key: 'volcengine_ark_api_key',
    title: '火山方舟',
    subtitle: 'Volcengine Ark · Seed Evolving 主脑 / 图像 / 视频 2.6 / 音频 1.5',
    tip: '首次使用需在「开通管理」启用对应模型',
    placeholder: '粘贴火山方舟 API Key',
    apiKeyUrl: 'https://console.volcengine.com/ark/region:ark+cn-beijing/apiKey',
    apiKeyLinkLabel: '获取 Key',
    secondaryUrl: 'https://console.volcengine.com/ark/region:ark+cn-beijing/openManagement',
    secondaryLinkLabel: '开通管理',
  },
  {
    key: 'volcengine_speech_api_key',
    title: '火山语音',
    subtitle: 'Volcengine Speech · 音频 1.0、语音识别与 ICL 2.0 声音复刻',
    tip: '未配置时自动启用多模态语音识别兜底；支持展开配置 ICL 2.0 复刻槽位',
    placeholder: '粘贴火山语音 API Key',
    apiKeyUrl: 'https://console.volcengine.com/speech/new/setting/apikeys',
    apiKeyLinkLabel: '获取 Key',
  },
];

type KlingAuthMode = 'api_key' | 'ak_sk';

const KLING_AUTH_MODE_OPTIONS: readonly SegmentedOption<KlingAuthMode>[] = [
  { value: 'api_key', label: '单一 API Key' },
  { value: 'ak_sk', label: 'AK + SK 双密钥 JWT' },
];

const ALL_PROVIDER_SETTING_KEYS: readonly ProviderSettingKey[] = [
  'deepseek_api_key',
  'volcengine_ark_api_key',
  'volcengine_speech_api_key',
  'volcengine_speech_app_id',
  'volcengine_speech_access_token',
  'volcengine_icl_speaker_id',
  'dashscope_api_key',
  'dashscope_endpoint',
  'minimax_api_key',
  'kling_api_key',
  'kling_access_key',
  'kling_secret_key',
];

export function ProvidersSection({
  registerSave,
  onDirtyChange,
  onSubmitEnter,
  closeModal,
}: {
  registerSave: (fn: (() => Promise<void>) | null) => void;
  onDirtyChange: (dirty: boolean) => void;
  onSubmitEnter: () => void;
  closeModal: (opts?: { keepPendingByok?: boolean }) => void;
}) {
  const [data, setData] = useState<ProviderSettingsData | null>(null);
  const [loadError, setLoadError] = useState('');
  const [reloadTick, setReloadTick] = useState(0);
  const [drafts, setDrafts] = useState<Partial<Record<ProviderSettingKey, string>>>({});
  const [cleared, setCleared] = useState<Set<ProviderSettingKey>>(new Set());
  const [revealed, setRevealed] = useState<Set<ProviderSettingKey>>(new Set());

  const [balance, setBalance] = useState<DeepSeekBalanceData | null>(null);
  const [balanceLoading, setBalanceLoading] = useState(false);
  const [balanceError, setBalanceError] = useState('');

  const [modelCheck, setModelCheck] = useState<VolcengineModelCheckResult | null>(null);
  const [checkLoading, setCheckLoading] = useState(false);
  const [checkError, setCheckError] = useState('');

  const [dashCheck, setDashCheck] = useState<DashScopeCheckResult | null>(null);
  const [dashCheckLoading, setDashCheckLoading] = useState(false);
  const [dashCheckError, setDashCheckError] = useState('');

  const [minimaxCheck, setMinimaxCheck] = useState<MinimaxCheckResult | null>(null);
  const [minimaxCheckLoading, setMinimaxCheckLoading] = useState(false);
  const [minimaxCheckError, setMinimaxCheckError] = useState('');

  const [klingAuthMode, setKlingAuthMode] = useState<KlingAuthMode>('api_key');
  const [klingCheck, setKlingCheck] = useState<KlingCheckResult | null>(null);
  const [klingCheckLoading, setKlingCheckLoading] = useState(false);
  const [klingCheckError, setKlingCheckError] = useState('');

  // Volcengine ICL 2.0 collapsible advanced credentials section
  const [iclAdvancedOpen, setIclAdvancedOpen] = useState(false);

  // My Cloned Voices management block
  const [voiceClones, setVoiceClones] = useState<VoiceCloneRecord[]>([]);
  const [voiceClonesLoading, setVoiceClonesLoading] = useState(false);
  const [voiceClonesError, setVoiceClonesError] = useState('');
  const [deletingCloneId, setDeletingCloneId] = useState<string | null>(null);
  const [confirmDeleteCloneId, setConfirmDeleteCloneId] = useState<string | null>(null);
  const [copiedCloneId, setCopiedCloneId] = useState<string | null>(null);
  const [playingCloneId, setPlayingCloneId] = useState<string | null>(null);
  const cloneAudioRef = useRef<HTMLAudioElement | null>(null);

  const pendingByokAction = useRuntimeStore((s) => s.pendingByokAction);
  const currentAgentModel = usePreferencesStore((s) => s.agentModel);

  const isDirty = useMemo(() => {
    if (cleared.size > 0) return true;
    return ALL_PROVIDER_SETTING_KEYS.some((k) => {
      if (klingAuthMode === 'ak_sk' && k === 'kling_api_key') return false;
      if (
        klingAuthMode === 'api_key' &&
        (k === 'kling_access_key' || k === 'kling_secret_key')
      ) {
        return false;
      }
      return Boolean((drafts[k] ?? '').trim());
    });
  }, [drafts, cleared, klingAuthMode]);

  useEffect(() => {
    onDirtyChange(isDirty);
    return () => onDirtyChange(false);
  }, [isDirty, onDirtyChange]);

  const balanceReqSeqRef = useRef(0);
  const volcengineCheckSeqRef = useRef(0);
  const dashScopeCheckSeqRef = useRef(0);
  const minimaxCheckSeqRef = useRef(0);
  const klingCheckSeqRef = useRef(0);
  const voiceClonesReqSeqRef = useRef(0);

  const stopCloneAudition = useCallback(() => {
    const el = cloneAudioRef.current;
    if (el) {
      el.pause();
      el.currentTime = 0;
    }
    setPlayingCloneId(null);
  }, []);

  const toggleCloneAudition = useCallback(
    (rec: VoiceCloneRecord) => {
      const url = (rec.source_audio_url || '').trim();
      if (!url) return;
      if (playingCloneId === rec.id) {
        stopCloneAudition();
        return;
      }
      if (!cloneAudioRef.current) {
        const a = new Audio();
        a.onended = () => setPlayingCloneId(null);
        a.onerror = () => setPlayingCloneId(null);
        cloneAudioRef.current = a;
      }
      const el = cloneAudioRef.current;
      el.pause();
      el.src = url;
      el.currentTime = 0;
      setPlayingCloneId(rec.id);
      void el.play().catch(() => setPlayingCloneId(null));
    },
    [playingCloneId, stopCloneAudition],
  );

  const loadVoiceClones = useCallback(async () => {
    const seq = ++voiceClonesReqSeqRef.current;
    setVoiceClonesLoading(true);
    setVoiceClonesError('');
    try {
      const list = await listVoiceClonesApi({ includeEnrolling: true });
      if (seq !== voiceClonesReqSeqRef.current) return;
      setVoiceClones(list.filter((r) => r.status !== 'deleted'));
    } catch (err) {
      if (seq !== voiceClonesReqSeqRef.current) return;
      setVoiceClonesError(err instanceof Error ? err.message : '加载复刻音色列表失败');
    } finally {
      if (seq === voiceClonesReqSeqRef.current) {
        setVoiceClonesLoading(false);
      }
    }
  }, []);

  const handleDeleteVoiceClone = useCallback(
    async (rec: VoiceCloneRecord) => {
      if (deletingCloneId) return;
      setDeletingCloneId(rec.id);
      try {
        const res = await deleteVoiceCloneApi(rec.id);
        if (playingCloneId === rec.id) {
          stopCloneAudition();
        }
        setVoiceClones((prev) => prev.filter((item) => item.id !== rec.id));
        setConfirmDeleteCloneId(null);
        const vendorWarn = (res.warning || res.vendor_error || '').trim();
        if (res.vendor_deleted === false) {
          if (vendorWarn) {
            useRuntimeStore
              .getState()
              .showToast(`已从本地移除音色「${rec.name}」，云端同步提示：${vendorWarn}`, 'warning');
          } else if (rec.provider === 'volcengine') {
            useRuntimeStore
              .getState()
              .showToast(`已从本地移除该音色记录（火山槽位需在控制台管理）`, 'info');
          } else {
            useRuntimeStore
              .getState()
              .showToast(`已从本地移除复刻音色记录「${rec.name}」`, 'info');
          }
        } else {
          useRuntimeStore.getState().showToast(`已删除复刻音色「${rec.name}」并释放配额`, 'success');
        }
      } catch (err) {
        useRuntimeStore
          .getState()
          .showToast(err instanceof Error ? err.message : '删除复刻音色失败', 'warning');
      } finally {
        setDeletingCloneId(null);
      }
    },
    [deletingCloneId, playingCloneId, stopCloneAudition],
  );

  useEffect(() => {
    return () => {
      balanceReqSeqRef.current += 1;
      volcengineCheckSeqRef.current += 1;
      dashScopeCheckSeqRef.current += 1;
      minimaxCheckSeqRef.current += 1;
      klingCheckSeqRef.current += 1;
      voiceClonesReqSeqRef.current += 1;
      const el = cloneAudioRef.current;
      if (el) {
        el.pause();
        el.removeAttribute('src');
        cloneAudioRef.current = null;
      }
    };
  }, []);

  const loadBalance = useCallback(async (draftKey?: string) => {
    const seq = ++balanceReqSeqRef.current;
    setBalanceLoading(true);
    setBalanceError('');
    try {
      const res = await fetchDeepSeekBalanceApi(draftKey);
      if (seq !== balanceReqSeqRef.current) return;
      setBalance(res);
    } catch (err) {
      if (seq !== balanceReqSeqRef.current) return;
      setBalance(null);
      setBalanceError(err instanceof Error ? err.message : '查询余额失败');
    } finally {
      if (seq === balanceReqSeqRef.current) {
        setBalanceLoading(false);
      }
    }
  }, []);

  const runVolcengineModelCheck = useCallback(async (draftKey?: string) => {
    const seq = ++volcengineCheckSeqRef.current;
    setCheckLoading(true);
    setCheckError('');
    try {
      const res = await checkVolcengineModelsApi(draftKey);
      if (seq !== volcengineCheckSeqRef.current) return;
      setModelCheck(res);
    } catch (err) {
      if (seq !== volcengineCheckSeqRef.current) return;
      setModelCheck(null);
      setCheckError(err instanceof Error ? err.message : '检测模型开通状态失败');
    } finally {
      if (seq === volcengineCheckSeqRef.current) {
        setCheckLoading(false);
      }
    }
  }, []);

  const runDashScopeCheck = useCallback(async (draftKey?: string, draftEndpoint?: string) => {
    const seq = ++dashScopeCheckSeqRef.current;
    setDashCheckLoading(true);
    setDashCheckError('');
    try {
      const res = await checkDashScopeConnectionApi({
        apiKey: draftKey,
        endpoint: draftEndpoint,
      });
      if (seq !== dashScopeCheckSeqRef.current) return;
      setDashCheck(res);
    } catch (err) {
      if (seq !== dashScopeCheckSeqRef.current) return;
      setDashCheck(null);
      setDashCheckError(err instanceof Error ? err.message : '检测阿里云百炼连通状态失败');
    } finally {
      if (seq === dashScopeCheckSeqRef.current) {
        setDashCheckLoading(false);
      }
    }
  }, []);

  const runMinimaxCheck = useCallback(async (draftKey?: string) => {
    const seq = ++minimaxCheckSeqRef.current;
    setMinimaxCheckLoading(true);
    setMinimaxCheckError('');
    try {
      const res = await checkMinimaxConnectionApi(draftKey ? { apiKey: draftKey } : {});
      if (seq !== minimaxCheckSeqRef.current) return;
      setMinimaxCheck(res);
    } catch (err) {
      if (seq !== minimaxCheckSeqRef.current) return;
      setMinimaxCheck(null);
      setMinimaxCheckError(err instanceof Error ? err.message : '检测 MiniMax 连通状态失败');
    } finally {
      if (seq === minimaxCheckSeqRef.current) {
        setMinimaxCheckLoading(false);
      }
    }
  }, []);

  const runKlingCheck = useCallback(
    async (opts?: { apiKey?: string; accessKey?: string; secretKey?: string }) => {
      const seq = ++klingCheckSeqRef.current;
      setKlingCheckLoading(true);
      setKlingCheckError('');
      try {
        const res = await checkKlingConnectionApi(opts ?? {});
        if (seq !== klingCheckSeqRef.current) return;
        setKlingCheck(res);
      } catch (err) {
        if (seq !== klingCheckSeqRef.current) return;
        setKlingCheck(null);
        setKlingCheckError(err instanceof Error ? err.message : '检测快手可灵连通状态失败');
      } finally {
        if (seq === klingCheckSeqRef.current) {
          setKlingCheckLoading(false);
        }
      }
    },
    [],
  );

  const applyLoaded = useCallback(
    (
      next: ProviderSettingsData,
      opts?: { fromSave?: boolean; savedKeys?: ReadonlySet<ProviderSettingKey> },
    ) => {
      setData(next);
      setDrafts({});
      setCleared(new Set());
      const nextStatus = mapProviderSettingsToRuntimeStatus(next);
      useRuntimeStore.getState().setProviderStatus(nextStatus);

      const hasKlingAkSk = Boolean(
        next.fields?.kling_access_key?.configured || next.fields?.kling_secret_key?.configured,
      );
      const hasKlingApiKey = Boolean(next.fields?.kling_api_key?.configured);
      setKlingAuthMode(hasKlingAkSk && !hasKlingApiKey ? 'ak_sk' : 'api_key');

      if (next.deepseek_enabled) {
        void loadBalance();
      } else {
        balanceReqSeqRef.current += 1;
        setBalanceLoading(false);
        setBalance(null);
        setBalanceError('');
      }
      if (!next.ark_enabled) {
        volcengineCheckSeqRef.current += 1;
        setCheckLoading(false);
        setModelCheck(null);
        setCheckError('');
      }
      if (
        !next.dashscope_enabled &&
        !next.dashscope_audio_enabled &&
        !next.fields?.dashscope_api_key?.configured
      ) {
        dashScopeCheckSeqRef.current += 1;
        setDashCheckLoading(false);
        setDashCheck(null);
        setDashCheckError('');
      }
      if (!nextStatus.minimaxEnabled && !next.fields?.minimax_api_key?.configured) {
        minimaxCheckSeqRef.current += 1;
        setMinimaxCheckLoading(false);
        setMinimaxCheck(null);
        setMinimaxCheckError('');
      }
      if (!nextStatus.klingEnabled && !hasKlingApiKey && !hasKlingAkSk) {
        klingCheckSeqRef.current += 1;
        setKlingCheckLoading(false);
        setKlingCheck(null);
        setKlingCheckError('');
      }

      const hasPendingByok = Boolean(useRuntimeStore.getState().pendingByokAction);
      if (!hasPendingByok) {
        usePreferencesStore.getState().syncAgentModelForProviderStatus(nextStatus);
      }

      if (hasPendingByok) {
        const activeBrain = usePreferencesStore.getState().agentModel;
        const selectedBrainReady = isAgentProviderConfigured(activeBrain, nextStatus);
        let effectiveBrain: AgentModelSpec | null = null;
        if (selectedBrainReady) {
          effectiveBrain = activeBrain;
        } else if (opts?.fromSave) {
          if (opts.savedKeys?.has('volcengine_ark_api_key') && nextStatus.arkEnabled) {
            effectiveBrain = 'volcengine:doubao-seed-evolving';
            usePreferencesStore.getState().setAgentModel(effectiveBrain);
          } else if (opts.savedKeys?.has('deepseek_api_key') && nextStatus.deepseekEnabled) {
            effectiveBrain = DEFAULT_AGENT_MODEL;
            usePreferencesStore.getState().setAgentModel(effectiveBrain);
          }
        }
        if (effectiveBrain) {
          const pending = useRuntimeStore.getState().consumePendingByokAction();
          if (pending) {
            closeModal({ keepPendingByok: true });
            const readyLabel = isVolcengineAgentModel(effectiveBrain) ? '火山方舟' : 'DeepSeek';
            useRuntimeStore
              .getState()
              .showToast(`${readyLabel} 服务已就绪，正在继续执行创作指令…`, 'success');
            void pending();
          }
        }
      }
    },
    [loadBalance, closeModal],
  );

  useEffect(() => {
    let cancelled = false;
    setLoadError('');
    fetchProviderSettingsApi()
      .then((res) => {
        if (!cancelled) applyLoaded(res);
      })
      .catch((err) => {
        if (!cancelled) setLoadError(err instanceof Error ? err.message : '加载模型服务配置失败');
      });
    void loadVoiceClones();
    return () => {
      cancelled = true;
    };
  }, [applyLoaded, loadVoiceClones, reloadTick]);

  const save = useCallback(async () => {
    const patch: Partial<Record<ProviderSettingKey, string>> = {};
    for (const k of ALL_PROVIDER_SETTING_KEYS) {
      if (cleared.has(k)) {
        patch[k] = '';
        continue;
      }
      if (klingAuthMode === 'ak_sk' && k === 'kling_api_key') {
        continue;
      }
      if (
        klingAuthMode === 'api_key' &&
        (k === 'kling_access_key' || k === 'kling_secret_key')
      ) {
        continue;
      }
      const draft = (drafts[k] ?? '').trim();
      if (draft) patch[k] = draft;
    }

    const klKeyDraft = klingAuthMode === 'api_key' ? (drafts.kling_api_key ?? '').trim() : '';
    const klAkDraft = klingAuthMode === 'ak_sk' ? (drafts.kling_access_key ?? '').trim() : '';
    const klSkDraft = klingAuthMode === 'ak_sk' ? (drafts.kling_secret_key ?? '').trim() : '';

    const prevKlKeyConfigured = Boolean(data?.fields?.kling_api_key?.configured);
    const prevKlAkConfigured = Boolean(data?.fields?.kling_access_key?.configured);
    const prevKlSkConfigured = Boolean(data?.fields?.kling_secret_key?.configured);

    const hasFinalAk =
      Boolean(klAkDraft) || (prevKlAkConfigured && !cleared.has('kling_access_key'));
    const hasFinalSk =
      Boolean(klSkDraft) || (prevKlSkConfigured && !cleared.has('kling_secret_key'));

    const touchingKlingAkSk = 'kling_access_key' in patch || 'kling_secret_key' in patch;
    const savingKlingCreds = touchingKlingAkSk || 'kling_api_key' in patch;
    if (
      (klingAuthMode === 'ak_sk' && savingKlingCreds && hasFinalAk !== hasFinalSk) ||
      (klingAuthMode === 'api_key' && touchingKlingAkSk && !klKeyDraft && hasFinalAk !== hasFinalSk)
    ) {
      const errMsg = '可灵 AK + SK 鉴权需同时填写完整的 Access Key 与 Secret Key';
      setKlingCheckError(errMsg);
      throw new Error(errMsg);
    }

    if (
      klingAuthMode === 'ak_sk' &&
      savingKlingCreds &&
      hasFinalAk &&
      hasFinalSk &&
      !klKeyDraft &&
      prevKlKeyConfigured
    ) {
      patch.kling_api_key = '';
    } else if (
      klingAuthMode === 'api_key' &&
      Boolean(klKeyDraft) &&
      !klAkDraft &&
      !klSkDraft
    ) {
      patch.kling_access_key = '';
      patch.kling_secret_key = '';
    }

    if (Object.keys(patch).length === 0) return;
    if ('volcengine_ark_api_key' in patch) {
      setModelCheck(null);
      setCheckError('');
    }
    if ('dashscope_api_key' in patch || 'dashscope_endpoint' in patch) {
      setDashCheck(null);
      setDashCheckError('');
    }
    if ('minimax_api_key' in patch) {
      setMinimaxCheck(null);
      setMinimaxCheckError('');
    }
    if (
      'kling_api_key' in patch ||
      'kling_access_key' in patch ||
      'kling_secret_key' in patch
    ) {
      setKlingCheck(null);
      setKlingCheckError('');
    }
    const savedKeys = new Set(Object.keys(patch) as ProviderSettingKey[]);
    const next = await updateProviderSettingsApi(patch);
    applyLoaded(next, { fromSave: true, savedKeys });
  }, [drafts, cleared, applyLoaded, data, klingAuthMode]);

  const canSave = Boolean(data) && !loadError;

  useEffect(() => {
    if (!canSave) {
      registerSave(null);
      return;
    }
    registerSave(save);
    return () => registerSave(null);
  }, [canSave, registerSave, save]);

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

  const toggleSet = (
    setter: (fn: (prev: Set<ProviderSettingKey>) => Set<ProviderSettingKey>) => void,
    key: ProviderSettingKey,
    on: boolean,
  ) =>
    setter((prev) => {
      const next = new Set(prev);
      if (on) next.add(key);
      else next.delete(key);
      return next;
    });

  const primaryBalance = balance?.balance_infos?.[0];
  const primarySym =
    primaryBalance?.currency === 'CNY'
      ? '¥'
      : primaryBalance?.currency === 'USD'
        ? '$'
        : primaryBalance
          ? `${primaryBalance.currency} `
          : '';

  const arkAvailableCount = modelCheck
    ? modelCheck.models.filter((m) => m.status === 'available').length
    : 0;

  const deepseekMeta = PROVIDER_FIELDS[0];
  const arkMeta = PROVIDER_FIELDS[1];
  const speechMeta = PROVIDER_FIELDS[2];

  const renderProviderCard = (f: ProviderFieldMeta) => {
    const st = data.fields[f.key];
    const draftVal = drafts[f.key] ?? '';
    const isCleared = cleared.has(f.key);
    const isRevealed = revealed.has(f.key);
    const configured = Boolean(st?.configured) && !isCleared;

    return (
      <div key={f.key} className={`${PANEL_CLS} flex flex-col justify-between`}>
        <div>
          {/* Card Header */}
          <div className="flex flex-wrap items-start justify-between gap-2">
            <div className="min-w-0">
              <div className="flex items-center gap-2">
                <span className="text-[14px] font-semibold text-fg">{f.title}</span>
                {f.tip && <HelpTip label={f.tip} />}
                <Badge tone={configured ? 'ok' : isCleared ? 'danger' : 'neutral'}>
                  {configured ? '已配置' : isCleared ? '待清除' : '未配置'}
                </Badge>
              </div>
              <div className="mt-0.5 text-[11px] text-fg-faint">{f.subtitle}</div>
            </div>

            <div className="flex flex-wrap items-center gap-1.5">
              {f.secondaryUrl && f.secondaryLinkLabel && (
                <a
                  href={f.secondaryUrl}
                  target="_blank"
                  rel="noopener noreferrer"
                  className="inline-flex h-7 items-center gap-1 rounded-[8px] border border-line bg-control px-2.5 text-[12px] font-medium text-fg-muted hover:border-line-strong hover:text-fg"
                >
                  <span>{f.secondaryLinkLabel}</span>
                  <ExternalLink className="h-3 w-3 opacity-75" />
                </a>
              )}
              <a
                href={f.apiKeyUrl}
                target="_blank"
                rel="noopener noreferrer"
                className="inline-flex h-7 items-center gap-1 rounded-[8px] border border-line bg-control px-2.5 text-[12px] font-medium text-fg-muted hover:border-line-strong hover:text-fg"
              >
                <span>{f.apiKeyLinkLabel}</span>
                <ExternalLink className="h-3 w-3 opacity-75" />
              </a>
            </div>
          </div>

          {/* Stacked API Key Field */}
          <FieldBlock
            label="API Key"
            className="mt-3.5"
            meta={
              isCleared ? (
                <button
                  type="button"
                  onClick={() => toggleSet(setCleared, f.key, false)}
                  className="text-accent hover:underline cursor-pointer"
                >
                  撤销清除
                </button>
              ) : undefined
            }
          >
            <div className="flex items-center gap-2">
              <div className="relative min-w-0 flex-1">
                <input
                  type={
                    !isRevealed &&
                    draftVal &&
                    !(
                      typeof document !== 'undefined' &&
                      'WebkitTextSecurity' in document.documentElement.style
                    )
                      ? 'password'
                      : 'text'
                  }
                  name={`lumen_api_token_${f.key}`}
                  autoComplete={
                    !isRevealed &&
                    draftVal &&
                    !(
                      typeof document !== 'undefined' &&
                      'WebkitTextSecurity' in document.documentElement.style
                    )
                      ? 'new-password'
                      : 'off'
                  }
                  style={
                    !isRevealed &&
                    draftVal &&
                    typeof document !== 'undefined' &&
                    'WebkitTextSecurity' in document.documentElement.style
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
                    const v = e.target.value;
                    setDrafts((prev) => ({ ...prev, [f.key]: v }));
                    if (isCleared) toggleSet(setCleared, f.key, false);
                    if (f.key === 'deepseek_api_key' && balanceError) {
                      setBalanceError('');
                    }
                    if (f.key === 'volcengine_ark_api_key' && checkError) {
                      setCheckError('');
                    }
                  }}
                  placeholder={
                    isCleared
                      ? '点击右下角保存后将删除你的 Key'
                      : st?.configured
                        ? `已配置 ${st.value}（留空保持不变）`
                        : f.placeholder
                  }
                  className="h-8 w-full rounded-[8px] border border-line bg-control pr-8 pl-3 font-mono text-[12px] text-fg outline-none transition-colors placeholder:font-sans placeholder:text-fg-faint focus:border-accent focus:bg-panel focus:ring-2 focus:ring-accent-ring"
                />
                <button
                  type="button"
                  title={isRevealed ? '隐藏密钥' : '显示密钥'}
                  onClick={() => toggleSet(setRevealed, f.key, !isRevealed)}
                  className="absolute top-1/2 right-1.5 -translate-y-1/2 rounded-[6px] p-1 text-fg-faint hover:bg-hover hover:text-fg cursor-pointer"
                >
                  {isRevealed ? (
                    <EyeOff className="h-3.5 w-3.5" />
                  ) : (
                    <Eye className="h-3.5 w-3.5" />
                  )}
                </button>
              </div>

              {f.key === 'deepseek_api_key' && (
                <Button
                  variant="secondary"
                  size="md"
                  disabled={balanceLoading}
                  icon={
                    <RefreshCw
                      className={`h-3.5 w-3.5 ${balanceLoading ? 'animate-spin' : ''}`}
                    />
                  }
                  onClick={() => {
                    const draftKey = (drafts.deepseek_api_key ?? '').trim();
                    if (!draftKey && (!st?.configured || isCleared)) {
                      setBalanceError('请先粘贴你的 DeepSeek API Key');
                      return;
                    }
                    void loadBalance(draftKey || undefined);
                  }}
                >
                  {balanceLoading ? '查询中' : balance ? '刷新余额' : '查询余额'}
                </Button>
              )}

              {f.key === 'volcengine_ark_api_key' && (
                <Button
                  variant="secondary"
                  size="md"
                  disabled={checkLoading}
                  icon={
                    <RefreshCw
                      className={`h-3.5 w-3.5 ${checkLoading ? 'animate-spin' : ''}`}
                    />
                  }
                  onClick={() => {
                    const draftKey = (drafts.volcengine_ark_api_key ?? '').trim();
                    if (!draftKey && (!st?.configured || isCleared)) {
                      setCheckError('请先粘贴你的火山方舟 API Key');
                      return;
                    }
                    void runVolcengineModelCheck(draftKey || undefined);
                  }}
                >
                  {checkLoading ? '检测中' : modelCheck ? '重新检测' : '检测模型开通'}
                </Button>
              )}

              {((st?.configured && !isCleared) || Boolean(draftVal)) && (
                <IconButton
                  tone="danger"
                  size="md"
                  title={st?.configured && !isCleared ? '清除已保存的 Key' : '清空输入'}
                  onClick={() => {
                    if (st?.configured && !isCleared) {
                      toggleSet(setCleared, f.key, true);
                    }
                    setDrafts((prev) => ({ ...prev, [f.key]: '' }));
                    if (f.key === 'deepseek_api_key') {
                      setBalance(null);
                      setBalanceError('');
                    }
                    if (f.key === 'volcengine_ark_api_key') {
                      setModelCheck(null);
                      setCheckError('');
                    }
                  }}
                >
                  <Trash2 className="h-3.5 w-3.5" />
                </IconButton>
              )}
            </div>
          </FieldBlock>

          {/* Volcengine Speech ICL 2.0 Optional Speaker Slot & Training Credentials */}
          {f.key === 'volcengine_speech_api_key' && (() => {
            const spkSt = data.fields.volcengine_icl_speaker_id;
            const appIdSt = data.fields.volcengine_speech_app_id;
            const tokenSt = data.fields.volcengine_speech_access_token;
            const spkDraft = drafts.volcengine_icl_speaker_id ?? '';
            const appIdDraft = drafts.volcengine_speech_app_id ?? '';
            const tokenDraft = drafts.volcengine_speech_access_token ?? '';
            const spkCleared = cleared.has('volcengine_icl_speaker_id');
            const appIdCleared = cleared.has('volcengine_speech_app_id');
            const tokenCleared = cleared.has('volcengine_speech_access_token');
            const tokenRevealed = revealed.has('volcengine_speech_access_token');
            const hasAnyIclConfigured =
              (Boolean(spkSt?.configured) && !spkCleared) ||
              (Boolean(appIdSt?.configured) && !appIdCleared) ||
              (Boolean(tokenSt?.configured) && !tokenCleared);

            return (
              <div className="mt-3.5 border-t border-line pt-3">
                <button
                  type="button"
                  onClick={() => setIclAdvancedOpen((v) => !v)}
                  className="flex w-full items-center justify-between gap-2 text-left text-[12px] font-medium text-fg-muted transition-colors hover:text-fg cursor-pointer"
                >
                  <span className="inline-flex min-w-0 items-center gap-1.5">
                    <span className="truncate">ICL 2.0 声音复刻槽位与训练凭据（可选）</span>
                    <HelpTip label="每个 S_... 音色槽位限 10 次覆写训练（同音频自动命中缓存不扣次）。仅配 API Key + S_... 可直接合成已训练音色；补填 App ID 与 Access Token 后可在应用内发起训练。" />
                    {hasAnyIclConfigured && (
                      <Badge tone="ok" className="shrink-0">
                        已配置
                      </Badge>
                    )}
                  </span>
                  {iclAdvancedOpen ? (
                    <ChevronUp className="h-3.5 w-3.5 shrink-0 text-fg-faint" />
                  ) : (
                    <ChevronDown className="h-3.5 w-3.5 shrink-0 text-fg-faint" />
                  )}
                </button>

                {iclAdvancedOpen && (
                  <div className="mt-3 space-y-3 rounded-[10px] border border-line bg-control/45 p-3">
                    <div className="text-[11px] leading-relaxed text-fg-faint">
                      每个 <code className="font-mono text-fg-muted">S_...</code> 槽位限{' '}
                      <strong className="font-medium text-warn">10 次覆写训练</strong>
                      。仅填槽位即可直连合成；填写 App ID + Access Token 后支持在应用内直接上传参考音训练。
                    </div>

                    <FieldBlock
                      label="ICL 2.0 音色槽位 ID (Speaker ID)"
                      meta={
                        spkCleared ? (
                          <button
                            type="button"
                            onClick={() => toggleSet(setCleared, 'volcengine_icl_speaker_id', false)}
                            className="text-accent hover:underline cursor-pointer"
                          >
                            撤销清除
                          </button>
                        ) : undefined
                      }
                    >
                      <div className="flex items-center gap-2">
                        <input
                          type="text"
                          name="lumen_volcengine_icl_speaker_id"
                          autoComplete="off"
                          spellCheck={false}
                          value={spkDraft}
                          onKeyDown={(e) => {
                            if (e.key === 'Enter' && !e.nativeEvent.isComposing) {
                              e.preventDefault();
                              onSubmitEnter();
                            }
                          }}
                          onChange={(e) => {
                            setDrafts((prev) => ({
                              ...prev,
                              volcengine_icl_speaker_id: e.target.value,
                            }));
                            if (spkCleared) toggleSet(setCleared, 'volcengine_icl_speaker_id', false);
                          }}
                          placeholder={
                            spkCleared
                              ? '点击保存后将清除'
                              : spkSt?.configured
                                ? `已配置 ${spkSt.value}（留空保持不变）`
                                : 'S_xxxxxxxx'
                          }
                          className="h-8 min-w-0 flex-1 rounded-[8px] border border-line bg-control px-3 font-mono text-[12px] text-fg outline-none transition-colors placeholder:font-sans placeholder:text-fg-faint focus:border-accent focus:bg-panel focus:ring-2 focus:ring-accent-ring"
                        />
                        {((spkSt?.configured && !spkCleared) || Boolean(spkDraft)) && (
                          <IconButton
                            tone="danger"
                            size="sm"
                            title={spkSt?.configured && !spkCleared ? '清除已保存槽位' : '清空输入'}
                            onClick={() => {
                              if (spkSt?.configured && !spkCleared) {
                                toggleSet(setCleared, 'volcengine_icl_speaker_id', true);
                              }
                              setDrafts((prev) => ({ ...prev, volcengine_icl_speaker_id: '' }));
                            }}
                          >
                            <Trash2 className="h-3.5 w-3.5" />
                          </IconButton>
                        )}
                      </div>
                    </FieldBlock>

                    <FieldBlock
                      label="火山语音 App ID（应用内训练用）"
                      meta={
                        appIdCleared ? (
                          <button
                            type="button"
                            onClick={() => toggleSet(setCleared, 'volcengine_speech_app_id', false)}
                            className="text-accent hover:underline cursor-pointer"
                          >
                            撤销清除
                          </button>
                        ) : undefined
                      }
                    >
                      <div className="flex items-center gap-2">
                        <input
                          type="text"
                          name="lumen_volcengine_speech_app_id"
                          autoComplete="off"
                          spellCheck={false}
                          value={appIdDraft}
                          onKeyDown={(e) => {
                            if (e.key === 'Enter' && !e.nativeEvent.isComposing) {
                              e.preventDefault();
                              onSubmitEnter();
                            }
                          }}
                          onChange={(e) => {
                            setDrafts((prev) => ({
                              ...prev,
                              volcengine_speech_app_id: e.target.value,
                            }));
                            if (appIdCleared) toggleSet(setCleared, 'volcengine_speech_app_id', false);
                          }}
                          placeholder={
                            appIdCleared
                              ? '点击保存后将清除'
                              : appIdSt?.configured
                                ? `已配置 ${appIdSt.value}（留空保持不变）`
                                : '粘贴火山语音控制台 App ID'
                          }
                          className="h-8 min-w-0 flex-1 rounded-[8px] border border-line bg-control px-3 font-mono text-[12px] text-fg outline-none transition-colors placeholder:font-sans placeholder:text-fg-faint focus:border-accent focus:bg-panel focus:ring-2 focus:ring-accent-ring"
                        />
                        {((appIdSt?.configured && !appIdCleared) || Boolean(appIdDraft)) && (
                          <IconButton
                            tone="danger"
                            size="sm"
                            title={appIdSt?.configured && !appIdCleared ? '清除已保存 App ID' : '清空输入'}
                            onClick={() => {
                              if (appIdSt?.configured && !appIdCleared) {
                                toggleSet(setCleared, 'volcengine_speech_app_id', true);
                              }
                              setDrafts((prev) => ({ ...prev, volcengine_speech_app_id: '' }));
                            }}
                          >
                            <Trash2 className="h-3.5 w-3.5" />
                          </IconButton>
                        )}
                      </div>
                    </FieldBlock>

                    <FieldBlock
                      label="火山语音 Access Token（应用内训练用）"
                      meta={
                        tokenCleared ? (
                          <button
                            type="button"
                            onClick={() =>
                              toggleSet(setCleared, 'volcengine_speech_access_token', false)
                            }
                            className="text-accent hover:underline cursor-pointer"
                          >
                            撤销清除
                          </button>
                        ) : undefined
                      }
                    >
                      <div className="flex items-center gap-2">
                        <div className="relative min-w-0 flex-1">
                          <input
                            type={
                              !tokenRevealed &&
                              tokenDraft &&
                              !(
                                typeof document !== 'undefined' &&
                                'WebkitTextSecurity' in document.documentElement.style
                              )
                                ? 'password'
                                : 'text'
                            }
                            name="lumen_volcengine_speech_access_token"
                            autoComplete="off"
                            style={
                              !tokenRevealed &&
                              tokenDraft &&
                              typeof document !== 'undefined' &&
                              'WebkitTextSecurity' in document.documentElement.style
                                ? ({ WebkitTextSecurity: 'disc' } as CSSProperties)
                                : undefined
                            }
                            data-1p-ignore="true"
                            data-lpignore="true"
                            spellCheck={false}
                            value={tokenDraft}
                            onKeyDown={(e) => {
                              if (e.key === 'Enter' && !e.nativeEvent.isComposing) {
                                e.preventDefault();
                                onSubmitEnter();
                              }
                            }}
                            onChange={(e) => {
                              setDrafts((prev) => ({
                                ...prev,
                                volcengine_speech_access_token: e.target.value,
                              }));
                              if (tokenCleared) {
                                toggleSet(setCleared, 'volcengine_speech_access_token', false);
                              }
                            }}
                            placeholder={
                              tokenCleared
                                ? '点击保存后将清除'
                                : tokenSt?.configured
                                  ? `已配置 ${tokenSt.value}（留空保持不变）`
                                  : '粘贴火山语音 Access Token'
                            }
                            className="h-8 w-full rounded-[8px] border border-line bg-control pr-8 pl-3 font-mono text-[12px] text-fg outline-none transition-colors placeholder:font-sans placeholder:text-fg-faint focus:border-accent focus:bg-panel focus:ring-2 focus:ring-accent-ring"
                          />
                          <button
                            type="button"
                            title={tokenRevealed ? '隐藏 Token' : '显示 Token'}
                            onClick={() =>
                              toggleSet(setRevealed, 'volcengine_speech_access_token', !tokenRevealed)
                            }
                            className="absolute top-1/2 right-1.5 -translate-y-1/2 rounded-[6px] p-1 text-fg-faint hover:bg-hover hover:text-fg cursor-pointer"
                          >
                            {tokenRevealed ? (
                              <EyeOff className="h-3.5 w-3.5" />
                            ) : (
                              <Eye className="h-3.5 w-3.5" />
                            )}
                          </button>
                        </div>

                        {((tokenSt?.configured && !tokenCleared) || Boolean(tokenDraft)) && (
                          <IconButton
                            tone="danger"
                            size="sm"
                            title={
                              tokenSt?.configured && !tokenCleared
                                ? '清除已保存 Access Token'
                                : '清空输入'
                            }
                            onClick={() => {
                              if (tokenSt?.configured && !tokenCleared) {
                                toggleSet(setCleared, 'volcengine_speech_access_token', true);
                              }
                              setDrafts((prev) => ({
                                ...prev,
                                volcengine_speech_access_token: '',
                              }));
                            }}
                          >
                            <Trash2 className="h-3.5 w-3.5" />
                          </IconButton>
                        )}
                      </div>
                    </FieldBlock>
                  </div>
                )}
              </div>
            );
          })()}

          {/* DeepSeek Live Balance Feedback */}
          {f.key === 'deepseek_api_key' && balanceError && (
            <div className="mt-2.5 flex items-center gap-1.5 text-[12px] text-danger">
              <AlertCircle className="h-3.5 w-3.5 shrink-0" />
              <span>{balanceError}</span>
            </div>
          )}

          {f.key === 'deepseek_api_key' &&
            !balanceError &&
            balance &&
            balance.balance_infos.length > 0 && (
              <div className="mt-3 space-y-1.5">
                {balance.balance_infos.map((info) => {
                  const sym =
                    info.currency === 'CNY'
                      ? '¥'
                      : info.currency === 'USD'
                        ? '$'
                        : `${info.currency} `;
                  return (
                    <div
                      key={info.currency}
                      className="flex flex-wrap items-center justify-between gap-2 rounded-[8px] border border-line bg-control/65 px-3 py-2 text-[12px]"
                    >
                      <div className="flex items-center gap-2">
                        <span
                          className="h-2 w-2 shrink-0 rounded-full"
                          style={{
                            backgroundColor: balance.is_available
                              ? 'var(--lm-ok)'
                              : 'var(--lm-danger)',
                          }}
                        />
                        <span className="text-fg-muted">
                          {balance.is_available ? '可用余额' : '余额不足'}
                        </span>
                        <span className="font-mono text-[13px] font-semibold text-fg tabular-nums">
                          {sym}
                          {info.total_balance}
                        </span>
                      </div>

                      <div className="flex items-center gap-2.5 text-[11px] text-fg-faint tabular-nums">
                        <span>
                          充值{' '}
                          <strong className="font-mono font-medium text-fg-muted">
                            {sym}
                            {info.topped_up_balance}
                          </strong>
                        </span>
                        <span className="h-3 w-px bg-line" />
                        <span>
                          赠送{' '}
                          <strong className="font-mono font-medium text-fg-muted">
                            {sym}
                            {info.granted_balance}
                          </strong>
                        </span>
                      </div>
                    </div>
                  );
                })}
              </div>
            )}

          {/* Volcengine Ark 9-Model Activation Probe */}
          {f.key === 'volcengine_ark_api_key' && checkError && (
            <div className="mt-2.5 flex items-center gap-1.5 text-[12px] text-danger">
              <AlertCircle className="h-3.5 w-3.5 shrink-0" />
              <span>{checkError}</span>
            </div>
          )}

          {f.key === 'volcengine_ark_api_key' &&
            !checkError &&
            modelCheck &&
            modelCheck.models.length > 0 && (
              <div className="mt-3.5 space-y-2">
                <div className="flex flex-wrap items-center justify-between gap-2 text-[12px] text-fg-muted">
                  <span className="tabular-nums">
                    已开通{' '}
                    <strong className="font-semibold text-fg">{arkAvailableCount}</strong> /{' '}
                    {modelCheck.models.length} 个画布模型
                  </span>
                  {modelCheck.open_management_url && (
                    <a
                      href={modelCheck.open_management_url}
                      target="_blank"
                      rel="noopener noreferrer"
                      className="inline-flex items-center gap-1 text-[12px] font-medium text-accent hover:underline"
                    >
                      <span>前往开通管理</span>
                      <ExternalLink className="h-3 w-3" />
                    </a>
                  )}
                </div>

                <div className="grid grid-cols-1 gap-1.5 sm:grid-cols-2">
                  {modelCheck.models.map((item) => {
                    const catLabel =
                      item.category === 'image'
                        ? '生图'
                        : item.category === 'video'
                          ? '视频'
                          : item.category === 'audio'
                            ? '音频'
                            : '文本';
                    const dotColor =
                      item.status === 'available'
                        ? 'var(--lm-ok)'
                        : item.status === 'not_activated'
                          ? 'var(--lm-warn)'
                          : 'var(--lm-danger)';

                    return (
                      <div
                        key={item.model_id}
                        title={`${item.model_id}${item.detail ? ` · ${item.detail}` : ''}`}
                        className="flex items-center justify-between gap-2 rounded-[8px] border border-line bg-control/60 px-3 py-1.5 text-[12px]"
                      >
                        <div className="flex min-w-0 items-center gap-2">
                          <span
                            className="h-1.5 w-1.5 shrink-0 rounded-full"
                            style={{ backgroundColor: dotColor }}
                          />
                          <span className="shrink-0 rounded-[6px] border border-line bg-panel px-1.5 py-0.5 text-[11px] text-fg-faint">
                            {catLabel}
                          </span>
                          <span className="truncate font-medium text-fg">{item.label}</span>
                        </div>

                        <div className="flex shrink-0 items-center gap-1.5">
                          {item.status === 'available' ? (
                            <span className="text-[11px] font-medium text-ok">已开通</span>
                          ) : item.status === 'not_activated' ? (
                            <a
                              href={
                                modelCheck.open_management_url ||
                                f.secondaryUrl ||
                                'https://console.volcengine.com/ark/region:ark+cn-beijing/openManagement'
                              }
                              target="_blank"
                              rel="noopener noreferrer"
                              className="rounded-[6px] bg-warn/14 px-1.5 py-0.5 text-[11px] font-medium text-warn hover:bg-warn/22"
                            >
                              去开通 ↗
                            </a>
                          ) : (
                            <span className="max-w-[128px] truncate text-[11px] font-medium text-danger">
                              {item.detail || '状态异常'}
                            </span>
                          )}
                        </div>
                      </div>
                    );
                  })}
                </div>
              </div>
            )}
        </div>
      </div>
    );
  };

  const mappedStatus = mapProviderSettingsToRuntimeStatus(data);
  const dashKeyReady = Boolean(
    mappedStatus.dashscopeKeyEnabled ??
      data.dashscope_audio_enabled ??
      data.fields.dashscope_api_key?.configured,
  );
  const dashWorkspaceReady = Boolean(
    mappedStatus.dashscopeWorkspaceEnabled ?? data.dashscope_enabled,
  );
  const minimaxReady = Boolean(
    mappedStatus.minimaxEnabled ?? data.fields.minimax_api_key?.configured,
  );
  const klingReady = Boolean(
    mappedStatus.klingEnabled ??
      (data.fields.kling_api_key?.configured ||
        (data.fields.kling_access_key?.configured && data.fields.kling_secret_key?.configured)),
  );
  const selectedBrainReady = isAgentProviderConfigured(currentAgentModel, mappedStatus);

  return (
    <div className="space-y-4">
      {/* Pending Cold-Start BYOK Relay Banner */}
      {Boolean(pendingByokAction) && !selectedBrainReady && (
        <div className="flex items-center gap-2.5 rounded-[12px] border border-accent/35 bg-accent-soft px-4 py-2.5 text-[13px] font-medium text-fg">
          <KeyRound className="h-4 w-4 shrink-0 text-accent" />
          <span>
            {isVolcengineAgentModel(currentAgentModel)
              ? '已暂存你刚才提交的创作指令，填写并保存火山方舟 API Key 后将自动继续执行。'
              : !mappedStatus.deepseekEnabled && !mappedStatus.arkEnabled
                ? '已暂存你刚才提交的创作指令，填写并保存 DeepSeek 或火山方舟 API Key 后将自动继续执行。'
                : '已暂存你刚才提交的创作指令，填写并保存 DeepSeek API Key 后将自动继续执行。'}
          </span>
        </div>
      )}

      {/* Crisp Connection Status Header Strip (6 Providers) */}
      <div className="grid grid-cols-1 gap-3 rounded-[12px] border border-line bg-panel px-4 py-3 sm:grid-cols-2 lg:grid-cols-3">
        <div className="flex items-center gap-2.5">
          <span
            className="h-2 w-2 shrink-0 rounded-full"
            style={{
              backgroundColor: data.deepseek_enabled ? 'var(--lm-ok)' : 'var(--lm-fg-faint)',
            }}
          />
          <div className="min-w-0">
            <div className="text-[12px] font-semibold text-fg">DeepSeek</div>
            <div className="truncate text-[11px] text-fg-faint tabular-nums">
              {data.deepseek_enabled
                ? primaryBalance
                  ? `已连接 · 余额 ${primarySym}${primaryBalance.total_balance}`
                  : '已连接 · 主脑就绪'
                : data.ark_enabled
                  ? '未配置 · 可用火山主脑'
                  : '未配置'}
            </div>
          </div>
        </div>

        <div className="flex items-center gap-2.5">
          <span
            className="h-2 w-2 shrink-0 rounded-full"
            style={{
              backgroundColor: data.ark_enabled ? 'var(--lm-ok)' : 'var(--lm-fg-faint)',
            }}
          />
          <div className="min-w-0">
            <div className="text-[12px] font-semibold text-fg">火山方舟</div>
            <div className="truncate text-[11px] text-fg-faint tabular-nums">
              {data.ark_enabled
                ? modelCheck
                  ? `${arkAvailableCount} / ${modelCheck.models.length} 个模型已开通`
                  : '已连接 · 全模态与主脑就绪'
                : '未配置'}
            </div>
          </div>
        </div>

        <div className="flex items-center gap-2.5">
          <span
            className="h-2 w-2 shrink-0 rounded-full"
            style={{
              backgroundColor:
                dashWorkspaceReady || dashKeyReady ? 'var(--lm-ok)' : 'var(--lm-fg-faint)',
            }}
          />
          <div className="min-w-0">
            <div className="text-[12px] font-semibold text-fg">阿里云百炼</div>
            <div className="truncate text-[11px] text-fg-faint">
              {dashWorkspaceReady
                ? '已连接 · 全量模型与专属空间就绪'
                : dashKeyReady
                  ? '基础能力就绪 · 补专属域名可解锁 HappyWan'
                  : data.fields.dashscope_endpoint?.configured
                    ? '配置未完整 · 请补齐 API Key'
                    : '未配置 · 可选'}
            </div>
          </div>
        </div>

        <div className="flex items-center gap-2.5">
          <span
            className="h-2 w-2 shrink-0 rounded-full"
            style={{
              backgroundColor: minimaxReady ? 'var(--lm-ok)' : 'var(--lm-fg-faint)',
            }}
          />
          <div className="min-w-0">
            <div className="text-[12px] font-semibold text-fg">MiniMax 开放平台</div>
            <div className="truncate text-[11px] text-fg-faint">
              {minimaxReady ? '已连接 · 语音/配乐/海螺视频就绪' : '未配置 · 可选'}
            </div>
          </div>
        </div>

        <div className="flex items-center gap-2.5">
          <span
            className="h-2 w-2 shrink-0 rounded-full"
            style={{
              backgroundColor: klingReady ? 'var(--lm-ok)' : 'var(--lm-fg-faint)',
            }}
          />
          <div className="min-w-0">
            <div className="text-[12px] font-semibold text-fg">快手可灵开放平台</div>
            <div className="truncate text-[11px] text-fg-faint">
              {klingReady ? '已连接 · Kling 3.0 / 4.5 就绪' : '未配置 · 可选'}
            </div>
          </div>
        </div>

        <div className="flex items-center gap-2.5">
          <span
            className="h-2 w-2 shrink-0 rounded-full"
            style={{
              backgroundColor: data.speech_enabled ? 'var(--lm-ok)' : 'var(--lm-fg-faint)',
            }}
          />
          <div className="min-w-0">
            <div className="text-[12px] font-semibold text-fg">火山语音</div>
            <div className="truncate text-[11px] text-fg-faint">
              {data.speech_enabled
                ? '已连接'
                : data.deepseek_enabled || data.ark_enabled || dashKeyReady
                  ? '未配置 · 已启用语音兜底'
                  : '未配置 · 可选'}
            </div>
          </div>
        </div>
      </div>

      {/* Subtle Usage & Billing Audit Link */}
      <div className="flex flex-wrap items-center justify-between gap-2.5 rounded-[12px] border border-line bg-panel/85 px-4 py-2.5">
        <div className="flex min-w-0 items-center gap-2 text-[12px] font-medium text-fg">
          <BarChart3 className="h-3.5 w-3.5 shrink-0 text-accent" />
          <span className="truncate">用量与费用审计</span>
        </div>
        <button
          type="button"
          onClick={() => {
            closeModal();
            useCanvasStore.getState().enterAudit();
          }}
          className="inline-flex shrink-0 items-center gap-1 rounded-full px-2.5 py-1 text-[12px] font-medium text-accent transition-colors hover:bg-accent-soft cursor-pointer"
        >
          <span>查看详细调用与费用</span>
          <ArrowRight className="h-3.5 w-3.5" />
        </button>
      </div>

      {/* 2-Column Top Cards (DeepSeek + Volcengine Speech) */}
      <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
        {renderProviderCard(deepseekMeta)}
        {renderProviderCard(speechMeta)}
      </div>

      {/* Full-Width Volcengine Ark Card (with 2-Col 9-Model Probe List) */}
      {renderProviderCard(arkMeta)}

      {/* Full-Width Alibaba Cloud Bailian / Model Studio Card */}
      {(() => {
        const keySt = data.fields.dashscope_api_key;
        const epSt = data.fields.dashscope_endpoint;
        const keyDraft = drafts.dashscope_api_key ?? '';
        const epDraft = drafts.dashscope_endpoint ?? '';
        const keyCleared = cleared.has('dashscope_api_key');
        const epCleared = cleared.has('dashscope_endpoint');
        const keyRevealed = revealed.has('dashscope_api_key');
        const keyConfigured =
          (Boolean(mappedStatus.dashscopeKeyEnabled ?? keySt?.configured) && !keyCleared) ||
          false;
        const epConfigured = Boolean(epSt?.configured) && !epCleared;
        const workspaceConfigured =
          keyConfigured &&
          (Boolean(mappedStatus.dashscopeWorkspaceEnabled ?? epSt?.configured) && !epCleared);
        const missingKeyOnly = !keyConfigured && epConfigured && !keyCleared;

        return (
          <div className={PANEL_CLS}>
            <div className="flex flex-wrap items-start justify-between gap-2">
              <div className="min-w-0">
                <div className="flex flex-wrap items-center gap-2">
                  <span className="text-[14px] font-semibold text-fg">阿里云百炼</span>
                  <HelpTip label="仅填 API Key 即可保存并启用百炼双生图、万相 Wan 3.0、口型视频、全模态理解与声音复刻；若需使用 HappyWan（最长 45s），请同时填写同地域的业务空间专属域名" />
                  <Badge
                    tone={
                      keyConfigured
                        ? 'ok'
                        : keyCleared
                          ? 'danger'
                          : missingKeyOnly
                            ? 'warn'
                            : 'neutral'
                    }
                  >
                    {keyConfigured
                      ? 'API Key 已就绪'
                      : keyCleared
                        ? 'Key 待清除'
                        : missingKeyOnly
                          ? '缺少 API Key'
                          : '未配 Key'}
                  </Badge>
                  <Badge
                    tone={
                      workspaceConfigured
                        ? 'ok'
                        : epCleared
                          ? 'danger'
                          : missingKeyOnly
                            ? 'warn'
                            : 'neutral'
                    }
                  >
                    {workspaceConfigured
                      ? '专属空间已就绪'
                      : epCleared
                        ? '空间待清除'
                        : missingKeyOnly
                          ? '需补 Key'
                          : '专属空间可选'}
                  </Badge>
                </div>
                <div className="mt-1.5 flex flex-col gap-1 text-[11px] text-fg-faint">
                  <div className="flex flex-wrap items-center gap-1.5">
                    <span
                      className={`rounded-[5px] border px-1.5 py-0.5 text-[10px] font-medium ${
                        keyConfigured
                          ? 'border-ok/30 bg-ok/10 text-ok'
                          : 'border-line bg-control text-fg-muted'
                      }`}
                    >
                      仅需 API Key
                    </span>
                    <span>
                      Qwen-Image 3.0 Pro · Wan 2.7 Image Pro · 万相 Wan 3.0 / Prime · Wan 2.2 数字人口型 ·
                      Qwen 3.8 Omni · CosyVoice / Qwen3-TTS 声音复刻
                    </span>
                  </div>
                  <div className="flex flex-wrap items-center gap-1.5">
                    <span
                      className={`rounded-[5px] border px-1.5 py-0.5 text-[10px] font-medium ${
                        workspaceConfigured
                          ? 'border-ok/30 bg-ok/10 text-ok'
                          : 'border-line bg-control text-fg-muted'
                      }`}
                    >
                      + 业务空间专属域名
                    </span>
                    <span>HappyWan · HappyWan Prime</span>
                  </div>
                </div>
              </div>

              <div className="flex flex-wrap items-center gap-1.5">
                <a
                  href="https://bailian.console.aliyun.com/"
                  target="_blank"
                  rel="noopener noreferrer"
                  className="inline-flex h-7 items-center gap-1 rounded-[8px] border border-line bg-control px-2.5 text-[12px] font-medium text-fg-muted hover:border-line-strong hover:text-fg"
                >
                  <span>百炼控制台</span>
                  <ExternalLink className="h-3 w-3 opacity-75" />
                </a>
              </div>
            </div>

            <div className="mt-3.5 grid grid-cols-1 gap-3.5 md:grid-cols-2">
              <FieldBlock
                label="百炼 API Key"
                meta={
                  keyCleared ? (
                    <button
                      type="button"
                      onClick={() => toggleSet(setCleared, 'dashscope_api_key', false)}
                      className="text-accent hover:underline cursor-pointer"
                    >
                      撤销清除
                    </button>
                  ) : undefined
                }
              >
                <div className="flex items-center gap-2">
                  <div className="relative min-w-0 flex-1">
                    <input
                      type={
                        !keyRevealed &&
                        keyDraft &&
                        !(
                          typeof document !== 'undefined' &&
                          'WebkitTextSecurity' in document.documentElement.style
                        )
                          ? 'password'
                          : 'text'
                      }
                      name="lumen_api_token_dashscope_api_key"
                      autoComplete="off"
                      style={
                        !keyRevealed &&
                        keyDraft &&
                        typeof document !== 'undefined' &&
                        'WebkitTextSecurity' in document.documentElement.style
                          ? ({ WebkitTextSecurity: 'disc' } as CSSProperties)
                          : undefined
                      }
                      data-1p-ignore="true"
                      data-lpignore="true"
                      spellCheck={false}
                      value={keyDraft}
                      onKeyDown={(e) => {
                        if (e.key === 'Enter' && !e.nativeEvent.isComposing) {
                          e.preventDefault();
                          onSubmitEnter();
                        }
                      }}
                      onChange={(e) => {
                        setDrafts((prev) => ({ ...prev, dashscope_api_key: e.target.value }));
                        if (keyCleared) toggleSet(setCleared, 'dashscope_api_key', false);
                        if (dashCheckError) setDashCheckError('');
                      }}
                      placeholder={
                        keyCleared
                          ? '点击右下角保存后将删除你的 Key'
                          : keySt?.configured
                            ? `已配置 ${keySt.value}（留空保持不变）`
                            : '粘贴阿里云百炼 API Key (sk-...)'
                      }
                      className="h-8 w-full rounded-[8px] border border-line bg-control pr-8 pl-3 font-mono text-[12px] text-fg outline-none transition-colors placeholder:font-sans placeholder:text-fg-faint focus:border-accent focus:bg-panel focus:ring-2 focus:ring-accent-ring"
                    />
                    <button
                      type="button"
                      title={keyRevealed ? '隐藏密钥' : '显示密钥'}
                      onClick={() => toggleSet(setRevealed, 'dashscope_api_key', !keyRevealed)}
                      className="absolute top-1/2 right-1.5 -translate-y-1/2 rounded-[6px] p-1 text-fg-faint hover:bg-hover hover:text-fg cursor-pointer"
                    >
                      {keyRevealed ? (
                        <EyeOff className="h-3.5 w-3.5" />
                      ) : (
                        <Eye className="h-3.5 w-3.5" />
                      )}
                    </button>
                  </div>

                  {((keySt?.configured && !keyCleared) || Boolean(keyDraft)) && (
                    <IconButton
                      tone="danger"
                      size="md"
                      title={keySt?.configured && !keyCleared ? '清除已保存的 Key' : '清空输入'}
                      onClick={() => {
                        if (keySt?.configured && !keyCleared) {
                          toggleSet(setCleared, 'dashscope_api_key', true);
                        }
                        setDrafts((prev) => ({ ...prev, dashscope_api_key: '' }));
                        setDashCheck(null);
                        setDashCheckError('');
                      }}
                    >
                      <Trash2 className="h-3.5 w-3.5" />
                    </IconButton>
                  )}
                </div>
              </FieldBlock>

              <FieldBlock
                label="业务空间专属域名（可选）"
                meta={
                  epCleared ? (
                    <button
                      type="button"
                      onClick={() => toggleSet(setCleared, 'dashscope_endpoint', false)}
                      className="text-accent hover:underline cursor-pointer"
                    >
                      撤销清除
                    </button>
                  ) : undefined
                }
              >
                <div className="flex items-center gap-2">
                  <input
                    type="text"
                    name="lumen_dashscope_endpoint"
                    autoComplete="off"
                    spellCheck={false}
                    value={epDraft}
                    onKeyDown={(e) => {
                      if (e.key === 'Enter' && !e.nativeEvent.isComposing) {
                        e.preventDefault();
                        onSubmitEnter();
                      }
                    }}
                    onChange={(e) => {
                      setDrafts((prev) => ({ ...prev, dashscope_endpoint: e.target.value }));
                      if (epCleared) toggleSet(setCleared, 'dashscope_endpoint', false);
                      if (dashCheckError) setDashCheckError('');
                    }}
                    placeholder={
                      epCleared
                        ? '点击右下角保存后将清除'
                        : epSt?.configured
                          ? `当前：${epSt.value}`
                          : '可选，如 llm-xxxx 或 https://{WorkspaceId}.cn-beijing.maas.aliyuncs.com'
                    }
                    className="h-8 min-w-0 flex-1 rounded-[8px] border border-line bg-control px-3 font-mono text-[12px] text-fg outline-none transition-colors placeholder:font-sans placeholder:text-fg-faint focus:border-accent focus:bg-panel focus:ring-2 focus:ring-accent-ring"
                  />

                  <Button
                    variant="secondary"
                    size="md"
                    disabled={dashCheckLoading}
                    icon={
                      <RefreshCw
                        className={`h-3.5 w-3.5 ${dashCheckLoading ? 'animate-spin' : ''}`}
                      />
                    }
                    onClick={() => {
                      const dKey = keyDraft.trim();
                      const dEp = epDraft.trim();
                      if (!dKey && (!keySt?.configured || keyCleared)) {
                        setDashCheckError('请先填写阿里云百炼 API Key');
                        return;
                      }
                      void runDashScopeCheck(
                        dKey || undefined,
                        epCleared ? '' : dEp || undefined,
                      );
                    }}
                  >
                    {dashCheckLoading ? '检测中' : '测试连通'}
                  </Button>

                  {((epSt?.configured && !epCleared) || Boolean(epDraft)) && (
                    <IconButton
                      tone="danger"
                      size="md"
                      title={epSt?.configured && !epCleared ? '清除已保存的业务空间' : '清空输入'}
                      onClick={() => {
                        if (epSt?.configured && !epCleared) {
                          toggleSet(setCleared, 'dashscope_endpoint', true);
                        }
                        setDrafts((prev) => ({ ...prev, dashscope_endpoint: '' }));
                        setDashCheck(null);
                        setDashCheckError('');
                      }}
                    >
                      <Trash2 className="h-3.5 w-3.5" />
                    </IconButton>
                  )}
                </div>
              </FieldBlock>
            </div>

            {dashCheckError && (
              <div className="mt-2.5 flex items-center gap-1.5 text-[12px] text-danger">
                <AlertCircle className="h-3.5 w-3.5 shrink-0" />
                <span>{dashCheckError}</span>
              </div>
            )}

            {!dashCheckError && dashCheck && (
              <div
                className={`mt-3 flex flex-wrap items-center justify-between gap-2 rounded-[8px] border px-3 py-2 text-[12px] ${
                  dashCheck.ok
                    ? 'border-ok/30 bg-ok/8 text-fg'
                    : 'border-danger/30 bg-danger/8 text-danger'
                }`}
              >
                <div className="flex min-w-0 items-center gap-2">
                  <span
                    className="h-2 w-2 shrink-0 rounded-full"
                    style={{
                      backgroundColor: dashCheck.ok ? 'var(--lm-ok)' : 'var(--lm-danger)',
                    }}
                  />
                  <span className="break-words">{dashCheck.detail}</span>
                </div>
                {dashCheck.resolved_base_url && (
                  <span className="shrink-0 font-mono text-[11px] text-fg-faint">
                    {dashCheck.resolved_base_url}
                  </span>
                )}
              </div>
            )}
          </div>
        );
      })()}

      {/* 2-Column Domestic Direct Providers: MiniMax + Kling */}
      <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
        {/* MiniMax Open Platform Card */}
        {(() => {
          const mmSt = data.fields.minimax_api_key;
          const mmDraft = drafts.minimax_api_key ?? '';
          const mmCleared = cleared.has('minimax_api_key');
          const mmRevealed = revealed.has('minimax_api_key');
          const mmConfigured =
            (Boolean(mappedStatus.minimaxEnabled ?? mmSt?.configured) && !mmCleared) || false;

          const mmProbeStatus = String(
            (minimaxCheck as unknown as { status?: string } | null)?.status ?? '',
          );
          const isMmQuotaWarn = mmProbeStatus === 'quota_error';
          const isMmOk = Boolean(minimaxCheck && !isMmQuotaWarn && (minimaxCheck.ok || mmProbeStatus === 'available'));

          return (
            <div className={`${PANEL_CLS} flex flex-col justify-between`}>
              <div>
                <div className="flex flex-wrap items-start justify-between gap-2">
                  <div className="min-w-0">
                    <div className="flex items-center gap-2">
                      <span className="text-[14px] font-semibold text-fg">MiniMax 开放平台</span>
                      <Badge
                        tone={mmConfigured ? 'ok' : mmCleared ? 'danger' : 'neutral'}
                      >
                        {mmConfigured ? '已配置' : mmCleared ? '待清除' : '未配置'}
                      </Badge>
                    </div>
                    <div className="mt-1 flex flex-wrap gap-1 text-[10.5px] text-fg-muted">
                      <span className="rounded-[5px] border border-line bg-control/75 px-1.5 py-0.5">
                        Speech 2.8 HD/Turbo
                      </span>
                      <span
                        className="rounded-[5px] border border-line bg-control/75 px-1.5 py-0.5"
                        title="MiniMax 官方对新开通账号已关闭 Music API（错误码 2153），仅存量老付费账号可用"
                      >
                        Music 3.0（存量老号）
                      </span>
                      <span className="rounded-[5px] border border-line bg-control/75 px-1.5 py-0.5">
                        海螺 MiniMax H3 / Hailuo 2.3
                      </span>
                      <span className="rounded-[5px] border border-line bg-control/75 px-1.5 py-0.5">
                        MiniMax M4
                      </span>
                    </div>
                  </div>

                  <a
                    href="https://platform.minimaxi.com/"
                    target="_blank"
                    rel="noopener noreferrer"
                    className="inline-flex h-7 shrink-0 items-center gap-1 rounded-[8px] border border-line bg-control px-2.5 text-[12px] font-medium text-fg-muted hover:border-line-strong hover:text-fg"
                  >
                    <span>控制台</span>
                    <ExternalLink className="h-3 w-3 opacity-75" />
                  </a>
                </div>

                <FieldBlock
                  label="API Key"
                  className="mt-3.5"
                  meta={
                    mmCleared ? (
                      <button
                        type="button"
                        onClick={() => toggleSet(setCleared, 'minimax_api_key', false)}
                        className="text-accent hover:underline cursor-pointer"
                      >
                        撤销清除
                      </button>
                    ) : undefined
                  }
                >
                  <div className="flex items-center gap-2">
                    <div className="relative min-w-0 flex-1">
                      <input
                        type={
                          !mmRevealed &&
                          mmDraft &&
                          !(
                            typeof document !== 'undefined' &&
                            'WebkitTextSecurity' in document.documentElement.style
                          )
                            ? 'password'
                            : 'text'
                        }
                        name="lumen_api_token_minimax_api_key"
                        autoComplete="off"
                        style={
                          !mmRevealed &&
                          mmDraft &&
                          typeof document !== 'undefined' &&
                          'WebkitTextSecurity' in document.documentElement.style
                            ? ({ WebkitTextSecurity: 'disc' } as CSSProperties)
                            : undefined
                        }
                        data-1p-ignore="true"
                        data-lpignore="true"
                        spellCheck={false}
                        value={mmDraft}
                        onKeyDown={(e) => {
                          if (e.key === 'Enter' && !e.nativeEvent.isComposing) {
                            e.preventDefault();
                            onSubmitEnter();
                          }
                        }}
                        onChange={(e) => {
                          setDrafts((prev) => ({ ...prev, minimax_api_key: e.target.value }));
                          if (mmCleared) toggleSet(setCleared, 'minimax_api_key', false);
                          if (minimaxCheckError) setMinimaxCheckError('');
                        }}
                        placeholder={
                          mmCleared
                            ? '点击右下角保存后将删除你的 Key'
                            : mmSt?.configured
                              ? `已配置 ${mmSt.value}（留空保持不变）`
                              : '粘贴 MiniMax API Key'
                        }
                        className="h-8 w-full rounded-[8px] border border-line bg-control pr-8 pl-3 font-mono text-[12px] text-fg outline-none transition-colors placeholder:font-sans placeholder:text-fg-faint focus:border-accent focus:bg-panel focus:ring-2 focus:ring-accent-ring"
                      />
                      <button
                        type="button"
                        title={mmRevealed ? '隐藏密钥' : '显示密钥'}
                        onClick={() => toggleSet(setRevealed, 'minimax_api_key', !mmRevealed)}
                        className="absolute top-1/2 right-1.5 -translate-y-1/2 rounded-[6px] p-1 text-fg-faint hover:bg-hover hover:text-fg cursor-pointer"
                      >
                        {mmRevealed ? (
                          <EyeOff className="h-3.5 w-3.5" />
                        ) : (
                          <Eye className="h-3.5 w-3.5" />
                        )}
                      </button>
                    </div>

                    <Button
                      variant="secondary"
                      size="md"
                      disabled={minimaxCheckLoading}
                      icon={
                        <RefreshCw
                          className={`h-3.5 w-3.5 ${minimaxCheckLoading ? 'animate-spin' : ''}`}
                        />
                      }
                      onClick={() => {
                        const dKey = mmDraft.trim();
                        if (!dKey && (!mmSt?.configured || mmCleared)) {
                          setMinimaxCheckError('请先粘贴你的 MiniMax API Key');
                          return;
                        }
                        void runMinimaxCheck(dKey || undefined);
                      }}
                    >
                      {minimaxCheckLoading ? '检测中' : '检测连通性'}
                    </Button>

                    {((mmSt?.configured && !mmCleared) || Boolean(mmDraft)) && (
                      <IconButton
                        tone="danger"
                        size="md"
                        title={mmSt?.configured && !mmCleared ? '清除已保存的 Key' : '清空输入'}
                        onClick={() => {
                          if (mmSt?.configured && !mmCleared) {
                            toggleSet(setCleared, 'minimax_api_key', true);
                          }
                          setDrafts((prev) => ({ ...prev, minimax_api_key: '' }));
                          setMinimaxCheck(null);
                          setMinimaxCheckError('');
                        }}
                      >
                        <Trash2 className="h-3.5 w-3.5" />
                      </IconButton>
                    )}
                  </div>
                </FieldBlock>

                {minimaxCheckError && (
                  <div className="mt-2.5 flex items-center gap-1.5 text-[12px] text-danger">
                    <AlertCircle className="h-3.5 w-3.5 shrink-0" />
                    <span>{minimaxCheckError}</span>
                  </div>
                )}

                {!minimaxCheckError && minimaxCheck && (
                  <div
                    className={`mt-3 flex items-center gap-2 rounded-[8px] border px-3 py-2 text-[12px] ${
                      isMmQuotaWarn
                        ? 'border-warn/35 bg-warn/10 text-warn'
                        : isMmOk
                          ? 'border-ok/30 bg-ok/8 text-fg'
                          : 'border-danger/30 bg-danger/8 text-danger'
                    }`}
                  >
                    <span
                      className="h-2 w-2 shrink-0 rounded-full"
                      style={{
                        backgroundColor: isMmQuotaWarn
                          ? 'var(--lm-warn)'
                          : isMmOk
                            ? 'var(--lm-ok)'
                            : 'var(--lm-danger)',
                      }}
                    />
                    <span className="min-w-0 break-words">{minimaxCheck.detail}</span>
                  </div>
                )}
              </div>
            </div>
          );
        })()}

        {/* Kling AI Open Platform Card */}
        {(() => {
          const klKeySt = data.fields.kling_api_key;
          const klAkSt = data.fields.kling_access_key;
          const klSkSt = data.fields.kling_secret_key;

          const klKeyDraft = drafts.kling_api_key ?? '';
          const klAkDraft = drafts.kling_access_key ?? '';
          const klSkDraft = drafts.kling_secret_key ?? '';

          const klKeyCleared = cleared.has('kling_api_key');
          const klAkCleared = cleared.has('kling_access_key');
          const klSkCleared = cleared.has('kling_secret_key');

          const klKeyRevealed = revealed.has('kling_api_key');
          const klSkRevealed = revealed.has('kling_secret_key');

          const apiKeyConfigured = Boolean(klKeySt?.configured) && !klKeyCleared;
          const akConfigured = Boolean(klAkSt?.configured) && !klAkCleared;
          const skConfigured = Boolean(klSkSt?.configured) && !klSkCleared;

          const klConfigured = apiKeyConfigured || (akConfigured && skConfigured);
          const klPartialAkSk = !apiKeyConfigured && akConfigured !== skConfigured;
          const klAnyCleared =
            !klConfigured && (klKeyCleared || klAkCleared || klSkCleared);

          const klProbeStatus = String(
            (klingCheck as unknown as { status?: string } | null)?.status ?? '',
          );
          const isKlQuotaWarn = klProbeStatus === 'quota_error';
          const isKlOk = Boolean(
            klingCheck && !isKlQuotaWarn && (klingCheck.ok || klProbeStatus === 'available'),
          );

          const handleProbeKling = () => {
            if (klingAuthMode === 'api_key') {
              const dKey = klKeyDraft.trim();
              if (!dKey && !apiKeyConfigured) {
                setKlingCheckError('请先粘贴你的可灵 API Key');
                return;
              }
              void runKlingCheck(dKey ? { apiKey: dKey } : {});
            } else {
              const dAk = klAkDraft.trim();
              const dSk = klSkDraft.trim();
              const hasAk = Boolean(dAk) || akConfigured;
              const hasSk = Boolean(dSk) || skConfigured;
              if (!hasAk || !hasSk) {
                setKlingCheckError('请完整填写可灵 Access Key 与 Secret Key');
                return;
              }
              if (dAk || dSk) {
                void runKlingCheck({
                  apiKey: '',
                  ...(dAk ? { accessKey: dAk } : {}),
                  ...(dSk ? { secretKey: dSk } : {}),
                });
              } else {
                void runKlingCheck({ apiKey: '' });
              }
            }
          };

          return (
            <div className={`${PANEL_CLS} flex flex-col justify-between`}>
              <div>
                <div className="flex flex-wrap items-start justify-between gap-2">
                  <div className="min-w-0">
                    <div className="flex items-center gap-2">
                      <span className="text-[14px] font-semibold text-fg">快手可灵开放平台</span>
                      <Badge
                        tone={
                          klConfigured
                            ? 'ok'
                            : klAnyCleared
                              ? 'danger'
                              : klPartialAkSk
                                ? 'warn'
                                : 'neutral'
                        }
                      >
                        {klConfigured
                          ? '已配置'
                          : klAnyCleared
                            ? '待清除'
                            : klPartialAkSk
                              ? '配置不完整'
                              : '未配置'}
                      </Badge>
                    </div>
                    <div className="mt-1 flex flex-wrap gap-1 text-[10.5px] text-fg-muted">
                      <span className="rounded-[5px] border border-line bg-control/75 px-1.5 py-0.5">
                        Kling 3.0
                      </span>
                      <span className="rounded-[5px] border border-line bg-control/75 px-1.5 py-0.5">
                        Kling 3.0 Omni
                      </span>
                      <span className="rounded-[5px] border border-line bg-control/75 px-1.5 py-0.5">
                        Kling 4.5 Preview
                      </span>
                    </div>
                  </div>

                  <a
                    href="https://app.klingai.com/cn/dev/"
                    target="_blank"
                    rel="noopener noreferrer"
                    className="inline-flex h-7 shrink-0 items-center gap-1 rounded-[8px] border border-line bg-control px-2.5 text-[12px] font-medium text-fg-muted hover:border-line-strong hover:text-fg"
                  >
                    <span>控制台</span>
                    <ExternalLink className="h-3 w-3 opacity-75" />
                  </a>
                </div>

                <div className="mt-3">
                  <SegmentedControl
                    size="sm"
                    fullWidth
                    value={klingAuthMode}
                    onChange={(mode) => {
                      setKlingAuthMode(mode);
                      setKlingCheckError('');
                    }}
                    options={KLING_AUTH_MODE_OPTIONS}
                  />
                </div>

                {klingAuthMode === 'api_key' ? (
                  <FieldBlock
                    label="API Key"
                    className="mt-3"
                    meta={
                      klKeyCleared ? (
                        <button
                          type="button"
                          onClick={() => toggleSet(setCleared, 'kling_api_key', false)}
                          className="text-accent hover:underline cursor-pointer"
                        >
                          撤销清除
                        </button>
                      ) : undefined
                    }
                  >
                    <div className="flex items-center gap-2">
                      <div className="relative min-w-0 flex-1">
                        <input
                          type={
                            !klKeyRevealed &&
                            klKeyDraft &&
                            !(
                              typeof document !== 'undefined' &&
                              'WebkitTextSecurity' in document.documentElement.style
                            )
                              ? 'password'
                              : 'text'
                          }
                          name="lumen_api_token_kling_api_key"
                          autoComplete="off"
                          style={
                            !klKeyRevealed &&
                            klKeyDraft &&
                            typeof document !== 'undefined' &&
                            'WebkitTextSecurity' in document.documentElement.style
                              ? ({ WebkitTextSecurity: 'disc' } as CSSProperties)
                              : undefined
                          }
                          data-1p-ignore="true"
                          data-lpignore="true"
                          spellCheck={false}
                          value={klKeyDraft}
                          onKeyDown={(e) => {
                            if (e.key === 'Enter' && !e.nativeEvent.isComposing) {
                              e.preventDefault();
                              onSubmitEnter();
                            }
                          }}
                          onChange={(e) => {
                            setDrafts((prev) => ({ ...prev, kling_api_key: e.target.value }));
                            if (klKeyCleared) toggleSet(setCleared, 'kling_api_key', false);
                            if (klingCheckError) setKlingCheckError('');
                          }}
                          placeholder={
                            klKeyCleared
                              ? '点击右下角保存后将删除你的 Key'
                              : klKeySt?.configured
                                ? `已配置 ${klKeySt.value}（留空保持不变）`
                                : '粘贴可灵单一 API Key'
                          }
                          className="h-8 w-full rounded-[8px] border border-line bg-control pr-8 pl-3 font-mono text-[12px] text-fg outline-none transition-colors placeholder:font-sans placeholder:text-fg-faint focus:border-accent focus:bg-panel focus:ring-2 focus:ring-accent-ring"
                        />
                        <button
                          type="button"
                          title={klKeyRevealed ? '隐藏密钥' : '显示密钥'}
                          onClick={() => toggleSet(setRevealed, 'kling_api_key', !klKeyRevealed)}
                          className="absolute top-1/2 right-1.5 -translate-y-1/2 rounded-[6px] p-1 text-fg-faint hover:bg-hover hover:text-fg cursor-pointer"
                        >
                          {klKeyRevealed ? (
                            <EyeOff className="h-3.5 w-3.5" />
                          ) : (
                            <Eye className="h-3.5 w-3.5" />
                          )}
                        </button>
                      </div>

                      <Button
                        variant="secondary"
                        size="md"
                        disabled={klingCheckLoading}
                        icon={
                          <RefreshCw
                            className={`h-3.5 w-3.5 ${klingCheckLoading ? 'animate-spin' : ''}`}
                          />
                        }
                        onClick={handleProbeKling}
                      >
                        {klingCheckLoading ? '检测中' : '检测连通性'}
                      </Button>

                      {(apiKeyConfigured || Boolean(klKeyDraft)) && (
                        <IconButton
                          tone="danger"
                          size="md"
                          title={apiKeyConfigured ? '清除已保存的 Key' : '清空输入'}
                          onClick={() => {
                            if (apiKeyConfigured) {
                              toggleSet(setCleared, 'kling_api_key', true);
                            }
                            setDrafts((prev) => ({ ...prev, kling_api_key: '' }));
                            setKlingCheck(null);
                            setKlingCheckError('');
                          }}
                        >
                          <Trash2 className="h-3.5 w-3.5" />
                        </IconButton>
                      )}
                    </div>
                  </FieldBlock>
                ) : (
                  <div className="mt-3 space-y-2.5">
                    <FieldBlock
                      label="Access Key (AK)"
                      meta={
                        klAkCleared ? (
                          <button
                            type="button"
                            onClick={() => {
                              const undoBoth =
                                klAkCleared &&
                                klSkCleared &&
                                !klAkDraft.trim() &&
                                !klSkDraft.trim();
                              toggleSet(setCleared, 'kling_access_key', false);
                              if (undoBoth) {
                                toggleSet(setCleared, 'kling_secret_key', false);
                              }
                            }}
                            className="text-accent hover:underline cursor-pointer"
                          >
                            撤销清除
                          </button>
                        ) : undefined
                      }
                    >
                      <div className="flex items-center gap-2">
                        <input
                          type="text"
                          name="lumen_kling_access_key"
                          autoComplete="off"
                          spellCheck={false}
                          value={klAkDraft}
                          onKeyDown={(e) => {
                            if (e.key === 'Enter' && !e.nativeEvent.isComposing) {
                              e.preventDefault();
                              onSubmitEnter();
                            }
                          }}
                          onChange={(e) => {
                            setDrafts((prev) => ({ ...prev, kling_access_key: e.target.value }));
                            if (klAkCleared) toggleSet(setCleared, 'kling_access_key', false);
                            if (klingCheckError) setKlingCheckError('');
                          }}
                          placeholder={
                            klAkCleared
                              ? '点击保存后将删除 AK'
                              : klAkSt?.configured
                                ? `已配置 ${klAkSt.value}（留空保持不变）`
                                : '粘贴可灵 Access Key'
                          }
                          className="h-8 min-w-0 flex-1 rounded-[8px] border border-line bg-control px-3 font-mono text-[12px] text-fg outline-none transition-colors placeholder:font-sans placeholder:text-fg-faint focus:border-accent focus:bg-panel focus:ring-2 focus:ring-accent-ring"
                        />
                        {(akConfigured || Boolean(klAkDraft)) && (
                          <IconButton
                            tone="danger"
                            size="md"
                            title={akConfigured ? '清除已保存的 AK' : '清空输入'}
                            onClick={() => {
                              if (akConfigured) {
                                toggleSet(setCleared, 'kling_access_key', true);
                                if (skConfigured && !klSkDraft.trim()) {
                                  toggleSet(setCleared, 'kling_secret_key', true);
                                }
                              }
                              setDrafts((prev) => ({ ...prev, kling_access_key: '' }));
                              setKlingCheck(null);
                              setKlingCheckError('');
                            }}
                          >
                            <Trash2 className="h-3.5 w-3.5" />
                          </IconButton>
                        )}
                      </div>
                    </FieldBlock>

                    <FieldBlock
                      label="Secret Key (SK)"
                      meta={
                        klSkCleared ? (
                          <button
                            type="button"
                            onClick={() => {
                              const undoBoth =
                                klAkCleared &&
                                klSkCleared &&
                                !klAkDraft.trim() &&
                                !klSkDraft.trim();
                              toggleSet(setCleared, 'kling_secret_key', false);
                              if (undoBoth) {
                                toggleSet(setCleared, 'kling_access_key', false);
                              }
                            }}
                            className="text-accent hover:underline cursor-pointer"
                          >
                            撤销清除
                          </button>
                        ) : undefined
                      }
                    >
                      <div className="flex items-center gap-2">
                        <div className="relative min-w-0 flex-1">
                          <input
                            type={
                              !klSkRevealed &&
                              klSkDraft &&
                              !(
                                typeof document !== 'undefined' &&
                                'WebkitTextSecurity' in document.documentElement.style
                              )
                                ? 'password'
                                : 'text'
                            }
                            name="lumen_api_token_kling_secret_key"
                            autoComplete="off"
                            style={
                              !klSkRevealed &&
                              klSkDraft &&
                              typeof document !== 'undefined' &&
                              'WebkitTextSecurity' in document.documentElement.style
                                ? ({ WebkitTextSecurity: 'disc' } as CSSProperties)
                                : undefined
                            }
                            data-1p-ignore="true"
                            data-lpignore="true"
                            spellCheck={false}
                            value={klSkDraft}
                            onKeyDown={(e) => {
                              if (e.key === 'Enter' && !e.nativeEvent.isComposing) {
                                e.preventDefault();
                                onSubmitEnter();
                              }
                            }}
                            onChange={(e) => {
                              setDrafts((prev) => ({ ...prev, kling_secret_key: e.target.value }));
                              if (klSkCleared) toggleSet(setCleared, 'kling_secret_key', false);
                              if (klingCheckError) setKlingCheckError('');
                            }}
                            placeholder={
                              klSkCleared
                                ? '点击保存后将删除 SK'
                                : klSkSt?.configured
                                  ? `已配置 ${klSkSt.value}（留空保持不变）`
                                  : '粘贴可灵 Secret Key'
                            }
                            className="h-8 w-full rounded-[8px] border border-line bg-control pr-8 pl-3 font-mono text-[12px] text-fg outline-none transition-colors placeholder:font-sans placeholder:text-fg-faint focus:border-accent focus:bg-panel focus:ring-2 focus:ring-accent-ring"
                          />
                          <button
                            type="button"
                            title={klSkRevealed ? '隐藏密钥' : '显示密钥'}
                            onClick={() => toggleSet(setRevealed, 'kling_secret_key', !klSkRevealed)}
                            className="absolute top-1/2 right-1.5 -translate-y-1/2 rounded-[6px] p-1 text-fg-faint hover:bg-hover hover:text-fg cursor-pointer"
                          >
                            {klSkRevealed ? (
                              <EyeOff className="h-3.5 w-3.5" />
                            ) : (
                              <Eye className="h-3.5 w-3.5" />
                            )}
                          </button>
                        </div>

                        <Button
                          variant="secondary"
                          size="md"
                          disabled={klingCheckLoading}
                          icon={
                            <RefreshCw
                              className={`h-3.5 w-3.5 ${klingCheckLoading ? 'animate-spin' : ''}`}
                            />
                          }
                          onClick={handleProbeKling}
                        >
                          {klingCheckLoading ? '检测中' : '检测连通性'}
                        </Button>

                        {(skConfigured || Boolean(klSkDraft)) && (
                          <IconButton
                            tone="danger"
                            size="md"
                            title={skConfigured ? '清除已保存的 SK' : '清空输入'}
                            onClick={() => {
                              if (skConfigured) {
                                toggleSet(setCleared, 'kling_secret_key', true);
                                if (akConfigured && !klAkDraft.trim()) {
                                  toggleSet(setCleared, 'kling_access_key', true);
                                }
                              }
                              setDrafts((prev) => ({ ...prev, kling_secret_key: '' }));
                              setKlingCheck(null);
                              setKlingCheckError('');
                            }}
                          >
                            <Trash2 className="h-3.5 w-3.5" />
                          </IconButton>
                        )}
                      </div>
                    </FieldBlock>
                  </div>
                )}

                {klingCheckError && (
                  <div className="mt-2.5 flex items-center gap-1.5 text-[12px] text-danger">
                    <AlertCircle className="h-3.5 w-3.5 shrink-0" />
                    <span>{klingCheckError}</span>
                  </div>
                )}

                {!klingCheckError && klingCheck && (
                  <div
                    className={`mt-3 flex items-center gap-2 rounded-[8px] border px-3 py-2 text-[12px] ${
                      isKlQuotaWarn
                        ? 'border-warn/35 bg-warn/10 text-warn'
                        : isKlOk
                          ? 'border-ok/30 bg-ok/8 text-fg'
                          : 'border-danger/30 bg-danger/8 text-danger'
                    }`}
                  >
                    <span
                      className="h-2 w-2 shrink-0 rounded-full"
                      style={{
                        backgroundColor: isKlQuotaWarn
                          ? 'var(--lm-warn)'
                          : isKlOk
                            ? 'var(--lm-ok)'
                            : 'var(--lm-danger)',
                      }}
                    />
                    <span className="min-w-0 break-words">{klingCheck.detail}</span>
                  </div>
                )}
              </div>
            </div>
          );
        })()}
      </div>

      {/* Compact My Cloned Voices Management Card */}
      <div className={PANEL_CLS}>
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex min-w-0 items-center gap-2">
            <span className="inline-flex h-7 w-7 shrink-0 items-center justify-center rounded-[9px] border border-line bg-control text-accent">
              <Mic className="h-3.5 w-3.5" />
            </span>
            <div className="min-w-0">
              <div className="flex items-center gap-2">
                <h3 className="text-[14px] font-semibold text-fg">我的复刻音色</h3>
                <Badge tone={voiceClones.length > 0 ? 'accent' : 'neutral'} className="tabular-nums">
                  {voiceClones.length}
                </Badge>
              </div>
              <div className="text-[11px] text-fg-faint">
                管理已缓存的高保真复刻音色；删除百炼音色将同步释放云端配额
              </div>
            </div>
          </div>

          <Button
            variant="secondary"
            size="sm"
            disabled={voiceClonesLoading}
            icon={<RefreshCw className={`h-3.5 w-3.5 ${voiceClonesLoading ? 'animate-spin' : ''}`} />}
            onClick={() => void loadVoiceClones()}
          >
            刷新
          </Button>
        </div>

        {voiceClonesError && (
          <div className="mt-3 flex items-center gap-1.5 text-[12px] text-danger">
            <AlertCircle className="h-3.5 w-3.5 shrink-0" />
            <span>{voiceClonesError}</span>
          </div>
        )}

        <div className="mt-3.5">
          {voiceClonesLoading && voiceClones.length === 0 ? (
            <div className="flex items-center justify-center gap-2 py-6 text-[12px] text-fg-faint">
              <Loader2 className="h-4 w-4 animate-spin" />
              <span>加载复刻音色中...</span>
            </div>
          ) : voiceClones.length === 0 ? (
            <div className="rounded-[10px] border border-dashed border-line bg-control/35 px-4 py-5 text-center text-[12px] text-fg-faint">
              暂无复刻音色。可在画布音频工坊点击「选段复刻为我的音色」，或在角色资产卡中「从画布音频一键复刻」。
            </div>
          ) : (
            <div className="space-y-2">
              {voiceClones.map((rec) => {
                const isPlaying = playingCloneId === rec.id;
                const isConfirmingDel = confirmDeleteCloneId === rec.id;
                const isDeleting = deletingCloneId === rec.id;
                const isIcl = isVolcengineIcl20Model(rec.target_model);
                const modelLabel = getShortNodeModelLabel('audio', rec.target_model);
                const copyTarget = rec.id || rec.vendor_voice_id;
                const statusTone =
                  rec.status === 'ready'
                    ? 'ok'
                    : rec.status === 'failed'
                      ? 'danger'
                      : 'warn';
                const statusLabel =
                  rec.status === 'ready'
                    ? '就绪'
                    : rec.status === 'failed'
                      ? '失败'
                      : '复刻中';

                return (
                  <div
                    key={rec.id}
                    className="flex flex-wrap items-center justify-between gap-2.5 rounded-[10px] border border-line bg-control/50 px-3 py-2 text-[12px]"
                  >
                    <div className="flex min-w-0 flex-1 items-center gap-2.5">
                      <button
                        type="button"
                        disabled={!rec.source_audio_url}
                        onClick={() => toggleCloneAudition(rec)}
                        title={
                          rec.source_audio_url
                            ? isPlaying
                              ? '停止试听'
                              : '试听参考音频'
                            : '暂无可试听参考音频'
                        }
                        className="flex h-7 w-7 shrink-0 items-center justify-center rounded-[7px] border border-line bg-panel text-fg-muted transition-colors hover:border-accent/40 hover:text-accent disabled:opacity-40 cursor-pointer disabled:cursor-not-allowed"
                      >
                        {isPlaying ? (
                          <Pause className="h-3.5 w-3.5" />
                        ) : (
                          <Play className="h-3.5 w-3.5 fill-current" />
                        )}
                      </button>

                      <div className="min-w-0 flex-1">
                        <div className="flex flex-wrap items-center gap-1.5">
                          <span className="max-w-[180px] truncate font-medium text-fg">
                            {rec.name}
                          </span>
                          <Badge tone={statusTone}>{statusLabel}</Badge>
                          <Badge tone="neutral">{modelLabel}</Badge>
                          {typeof rec.source_duration_sec === 'number' &&
                            rec.source_duration_sec > 0 && (
                              <span className="font-mono text-[11px] text-fg-faint tabular-nums">
                                {rec.source_duration_sec.toFixed(1)}s
                              </span>
                            )}
                          {isIcl && typeof rec.train_count === 'number' && rec.train_count > 0 && (
                            <span className="rounded-[5px] bg-warn/14 px-1.5 py-0.5 text-[10px] font-medium text-warn tabular-nums">
                              已训练 {rec.train_count}/{rec.max_train_count ?? 10}
                            </span>
                          )}
                        </div>
                        <div className="mt-0.5 truncate font-mono text-[11px] text-fg-faint">
                          {rec.id}
                          {rec.vendor_voice_id && rec.vendor_voice_id !== rec.id
                            ? ` · ${rec.vendor_voice_id}`
                            : ''}
                        </div>
                      </div>
                    </div>

                    <div className="flex shrink-0 items-center gap-1.5">
                      <IconButton
                        size="sm"
                        title={`复制音色 ID (${copyTarget})`}
                        onClick={() => {
                          if (!copyTarget) return;
                          void navigator.clipboard?.writeText(copyTarget).then(() => {
                            setCopiedCloneId(rec.id);
                            useRuntimeStore
                              .getState()
                              .showToast(`已复制音色 ID：${copyTarget}`, 'success');
                            window.setTimeout(() => {
                              setCopiedCloneId((prev) => (prev === rec.id ? null : prev));
                            }, 1600);
                          });
                        }}
                      >
                        {copiedCloneId === rec.id ? (
                          <Check className="h-3.5 w-3.5 text-ok" />
                        ) : (
                          <Copy className="h-3.5 w-3.5" />
                        )}
                      </IconButton>

                      {isConfirmingDel ? (
                        <div className="flex items-center gap-1">
                          <Button
                            variant="danger"
                            size="sm"
                            loading={isDeleting}
                            disabled={Boolean(deletingCloneId)}
                            onClick={() => void handleDeleteVoiceClone(rec)}
                          >
                            确认删除
                          </Button>
                          <Button
                            variant="ghost"
                            size="sm"
                            disabled={isDeleting}
                            onClick={() => setConfirmDeleteCloneId(null)}
                          >
                            取消
                          </Button>
                        </div>
                      ) : (
                        <IconButton
                          size="sm"
                          tone="danger"
                          disabled={Boolean(deletingCloneId)}
                          title="删除复刻音色并释放配额"
                          onClick={() => setConfirmDeleteCloneId(rec.id)}
                        >
                          <Trash2 className="h-3.5 w-3.5" />
                        </IconButton>
                      )}
                    </div>
                  </div>
                );
              })}
            </div>
          )}
        </div>
      </div>

      <div className="flex items-center gap-2 px-1 text-[12px] text-fg-faint">
        <KeyRound className="h-3.5 w-3.5 shrink-0" />
        <span>团队与共享画布中仅调用你本人的密钥</span>
      </div>
    </div>
  );
}
