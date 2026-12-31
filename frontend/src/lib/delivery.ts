import type { AgentClientAction, DeliveryReceipt, LumenMediaNode, NodeStatus } from '@/types/canvas';
import { activeMediaVersion } from './mediaNodeRules';
import { mediaSeconds } from './mediaFacts';

export function deliveryMetadata(raw: Record<string, unknown>, ids: string[]) {
  const input = raw.receipts;
  const receipts: Record<string, DeliveryReceipt> = Object.create(null);
  if (input && typeof input === 'object' && !Array.isArray(input)) {
    for (const id of ids) {
      const item = (input as Record<string, Partial<DeliveryReceipt>>)[id];
      if (!item || typeof item.version !== 'number' || !Number.isInteger(item.version) ||
          item.version < 1 || typeof item.content !== 'string' || !/^[a-f0-9]{64}$/.test(item.content)) continue;
      receipts[id] = {
        ...(Number.isSafeInteger(item.preview_checksum) ? { preview_checksum: item.preview_checksum } : {}),
        version: item.version,
        version_id: typeof item.version_id === 'string' ? item.version_id : null,
        content: item.content,
        origin: item.origin === 'generated' || item.origin === 'edited' ? item.origin : 'existing',
        evidence: typeof item.evidence === 'string' ? item.evidence : '',
        draft: typeof item.draft === 'number' ? item.draft : null,
        rendered: typeof item.rendered === 'number' ? item.rendered : null,
      };
    }
  }
  const runId = raw.run_id ?? raw.runId;
  return {
    ...(typeof runId === 'string' && runId ? { runId } : {}),
    ...(input !== undefined ? { receipts } : {}),
    ...(Array.isArray(raw.unavailable) && raw.unavailable.length ? {
      unavailable: raw.unavailable.filter((u): u is string => typeof u === 'string').slice(0, 50),
    } : {}),
  };
}

export function downloadReceipts(action: AgentClientAction, ids: string[]) {
  if (!action.receipts) return undefined;
  return Object.fromEntries(ids.map(id => {
    const item = action.receipts?.[id];
    if (!item) throw new Error('交付清单不完整，请重新确认版本');
    return [id, item.content];
  }));
}

// Adler-32 over the exact UTF-8 preview, including unsaved text edits. Only
// the server can authorize a download using the full delivery receipt.
export function previewChecksum(value: string) {
  let a = 1;
  let b = 0;
  for (const byte of new TextEncoder().encode(value)) {
    a = (a + byte) % 65521;
    b = (a + b) % 65521;
  }
  return b * 65536 + a;
}

export function deliveryProblem(node: LumenMediaNode, action: AgentClientAction, status?: NodeStatus) {
  const { output, modality, timelineSpec, params } = node.data;
  const item = action.receipts?.[node.id];
  if (action.receipts && !item) return '缺少交付记录';
  if (output?.error || status === 'failed') return '当前任务失败';
  if (status && status !== 'idle' && status !== 'done') return '待确认或生成中';
  const preview = modality === 'text' ? output?.text : output?.url;
  if (typeof preview !== 'string' || !preview.trim()) return '内容不可用';
  if (!item) return '';
  if (output?.versions && (!Array.isArray(output.versions) || output.versions.some(v => !v || typeof v !== 'object'))) {
    return '版本信息冲突，请重新核对';
  }
  const version = activeMediaVersion(output);
  const number = output?.active_version ?? version?.version;
  if ((output?.versions?.length && !version) || (number != null && number !== item.version) ||
      (item.version_id || output?.active_version_id) && item.version_id !== output?.active_version_id) {
    return '已切换版本，请重新核对';
  }
  if (item.preview_checksum != null && previewChecksum(preview) !== item.preview_checksum) {
    return '内容已变更，请重新核对';
  }
  const draft = timelineSpec ?? params?.timeline_spec;
  const revision = draft && typeof draft === 'object' ? (draft as { revision?: number }).revision : null;
  if (modality === 'video' && (revision ?? null) !== item.draft) return '剪辑草稿已更新，请打开工程核对';
  return '';
}

export function deliveryFacts(node: LumenMediaNode, receipt?: DeliveryReceipt) {
  if (!receipt) return '历史记录 · 展示当前版本';
  const { output, modality } = node.data;
  const source = { existing: '已有素材', generated: '本轮生成', edited: '本轮编辑' }[receipt.origin];
  const spec = [
    output?.width && output.height ? output.width + '×' + output.height : '',
    (modality === 'audio' || modality === 'video') && output?.duration
      ? (modality === 'video' && output.source === 'generated' ? '标称 ' : '') + mediaSeconds(output.duration) : '',
    modality === 'video' && output?.has_audio === false ? '无音轨' : '',
    output?.is_draft ? '草稿预览' : '',
    receipt.draft != null ? (receipt.rendered == null ? '预览修订未知' :
      '预览 r' + receipt.rendered) + ' · 草稿 r' + receipt.draft : '',
  ];
  return [source, 'v' + receipt.version, ...spec, receipt.evidence].filter(Boolean).join(' · ');
}
