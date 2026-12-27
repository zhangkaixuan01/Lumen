import { useLayoutEffect, useRef, useState } from 'react';
import type { LumenMediaNode, MediaNodeData } from '@/types/canvas';

// Refreshing a signed URL must not destroy an in-progress mask or selection.
// Retain all content selectors (e.g. versionId and image processing options).
function mediaLocator(url: string) {
  const query = url.indexOf('?');
  if (query < 0) return url;
  const params = new URLSearchParams(url.slice(query + 1));
  const fields = Array.from(params.keys());
  if (!fields.some(name => /^(?:x-(?:tos|amz|oss|goog)-)?signature$/i.test(name))) return url;
  for (const name of fields) {
    if (/^(?:x-(?:tos|amz|oss|goog)-(signature|algorithm|credential|date|expires|security-token|signedheaders)|signature|expires|accesskeyid|ossaccesskeyid)$/i.test(name)) {
      params.delete(name);
    }
  }
  return url.slice(0, query) + (params.size ? '?' + params.toString() : '');
}

export function studioSourceKey(output: MediaNodeData['output']) {
  return JSON.stringify([
    output?.active_version, output?.active_version_id, output?.asset_id,
    mediaLocator(output?.url || output?.thumbnail_url || ''),
  ]);
}

export function useStudioSource(node: LumenMediaNode | undefined) {
  const nodeId = node?.id;
  const key = studioSourceKey(node?.data.output);
  const previous = useRef({ nodeId, key });
  const [pending, setPending] = useState(false);
  const changed = !!nodeId && previous.current.nodeId === nodeId && previous.current.key !== key;
  useLayoutEffect(() => {
    previous.current = { nodeId, key };
    setPending(changed);
  }, [nodeId, key]);
  return { key, changed, pending: changed || pending, accept: () => setPending(false) };
}

export function StudioSourceNotice({ onContinue, onClose }: { onContinue: () => void; onClose: () => void }) {
  return (
    <div role="alertdialog" aria-modal="true" aria-label="来源素材已更新"
      className="absolute inset-0 z-10 flex items-center justify-center bg-scrim p-5">
      <div className="max-w-sm space-y-3 rounded-[14px] border border-line bg-panel p-5 text-sm text-fg shadow-lm-lg">
        <strong>来源素材已更新</strong>
        <p className="text-fg-muted">已重置依赖旧素材的编辑选项。请核对新版本后再继续操作。</p>
        <div className="flex justify-end gap-3">
          <button type="button" className="cursor-pointer px-2" onClick={onClose}>关闭工坊</button>
          <button type="button" autoFocus className="cursor-pointer rounded-lg bg-accent px-3 py-1.5 text-white"
            onClick={onContinue}>查看新素材</button>
        </div>
      </div>
    </div>
  );
}
