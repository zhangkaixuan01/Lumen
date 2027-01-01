import { useLayoutEffect, useRef, useState } from 'react';
import type { LumenMediaNode } from '@/types/canvas';

import { studioSourceKey } from '@/lib/mediaIdentity';

export { studioSourceKey };

export function useStudioSource(node: LumenMediaNode | undefined) {
  const nodeId = node?.id;
  const key = studioSourceKey(node?.data.output);
  const previous = useRef({ nodeId, key });
  const [failed, setFailed] = useState(false);
  const [attempt, setAttempt] = useState(0);
  const [pending, setPending] = useState(false);
  const changed = !!nodeId && previous.current.nodeId === nodeId && previous.current.key !== key;
  useLayoutEffect(() => {
    previous.current = { nodeId, key };
    setPending(changed);
    setFailed(false);
  }, [nodeId, key]);
  return {
    key, changed, pending: changed || pending, accept: () => setPending(false),
    failed, attempt, onError: () => setFailed(true), onLoad: () => setFailed(false),
    retry: () => { setFailed(false); setAttempt(v => v + 1); },
  };
}

export function StudioSourceNotice({ onContinue, onClose }: { onContinue: () => void; onClose: () => void }) {
  return (
    <div role="alertdialog" aria-modal="true" aria-label="来源素材已更新"
      className="absolute inset-0 z-10 flex items-center justify-center bg-scrim p-5">
      <div className="max-w-sm space-y-3 rounded-[14px] border border-line bg-panel p-5 text-sm text-fg shadow-lm-lg">
        <strong>来源素材已更新</strong>
        <p className="text-fg-muted">已重置选区和处理参数，请核对新版本。</p>
        <div className="flex justify-end gap-3">
          <button type="button" className="cursor-pointer px-2" onClick={onClose}>关闭工坊</button>
          <button type="button" autoFocus className="cursor-pointer rounded-lg bg-accent px-3 py-1.5 text-accent-fg"
            onClick={onContinue}>查看新素材</button>
        </div>
      </div>
    </div>
  );
}
