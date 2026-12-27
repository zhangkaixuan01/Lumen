import type { ResolveEditRequestResponse } from '@/lib/api';

export function permissionResultToast(
  result: ResolveEditRequestResponse,
  action: 'approve' | 'reject',
  scope?: 'canvas' | 'folder',
) {
  const approved = result.status === 'approved';
  const actual = !approved ? '已拒绝该编辑权限申请'
    : result.grant_scope === 'folder' ? '已授权编辑整个项目'
      : result.grant_scope === 'canvas' ? '已授权编辑该画布' : '已同意该编辑权限申请';
  const different = approved !== (action === 'approve') || (approved && scope && scope !== result.grant_scope);
  return {
    message: different ? '申请已处理，实际结果为' + actual : actual,
    tone: different || !approved ? 'info' as const : 'success' as const,
  };
}
