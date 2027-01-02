import type { ProviderSettingKey } from '@/api/settings';
import { useCopy } from '@/lib/localeText';
import type { providerEdits } from './providerEdits';

const names: Record<ProviderSettingKey, string> = {
  deepseek_api_key: 'DeepSeek API Key',
  volcengine_ark_api_key: 'Ark API Key',
  volcengine_speech_api_key: 'Speech API Key',
  volcengine_speech_app_id: 'Speech App ID',
  volcengine_speech_access_token: 'Speech Access Token',
  volcengine_icl_speaker_id: 'ICL Speaker ID',
  dashscope_api_key: 'DashScope API Key',
  dashscope_endpoint: 'DashScope Endpoint',
  minimax_api_key: 'MiniMax API Key',
  kling_api_key: 'Kling API Key',
  kling_access_key: 'Kling Access Key',
  kling_secret_key: 'Kling Secret Key',
};

export function CredentialRecovery({ edits, confirmed, onConfirm, onClear }: {
  edits: ReturnType<typeof providerEdits>;
  confirmed: boolean;
  onConfirm: (value: boolean) => void;
  onClear: (key: ProviderSettingKey, clear: boolean) => void;
}) {
  const copy = useCopy();
  return (
    <section className="space-y-2 rounded-xl border border-line bg-panel p-3 text-[13px]">
      <p role="status" className="text-warn">
        {copy('原配置无法读取。请先让管理员核对实例密钥。', '原設定無法讀取。請先讓管理員核對實例金鑰。',
          'Saved settings unreadable. Ask your administrator to check the instance secret first.')}
      </p>
      {edits.unreadable.map(key => {
        const cleared = edits.patch[key] === '';
        const action = cleared ? copy('撤销清除', '撤銷清除', 'Undo removal') : copy('清除', '清除', 'Remove');
        return <div key={key} className="flex flex-wrap items-center justify-between gap-2">
          <span>{names[key]}</span>
          {edits.implicit.has(key) ? copy('切换认证后将清除', '切換驗證後將清除', 'Removed when switching authentication')
            : <button type="button" className="min-h-8 text-accent" aria-label={action + ' ' + names[key]}
                onClick={() => onClear(key, !cleared)}>{action}</button>}
        </div>;
      })}
      {edits.affected.length > 0 && (
        <label className="flex items-start gap-2 text-fg">
          <input type="checkbox" checked={confirmed} onChange={e => onConfirm(e.target.checked)} className="mt-1" />
          <span>{copy('确认以下更改，原值将丢失', '確認以下變更，原值將遺失', 'Confirm changes. Previous values will be lost.')}
            {edits.affected.map(key => <span key={key} className="block">
              {edits.patch[key] ? copy('替换', '替換', 'Replace') : copy('清除', '清除', 'Remove')} {names[key]}
            </span>)}
          </span>
        </label>
      )}
    </section>
  );
}
