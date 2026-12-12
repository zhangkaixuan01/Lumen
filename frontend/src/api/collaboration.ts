import type {
  CollaboratorGrantItem,
  NotificationItem,
  PendingEditRequestItem,
  TeamItem,
  TeamMemberItem,
} from '@/types/canvas';
import { API_BASE, authHeaders, parseErrorMessage, TOKEN_STORAGE_KEY } from './client';

export interface CollaboratorPermissionsResponse {
  owner?: {
    user_id: string;
    username: string;
    nickname: string;
    avatar_url?: string | null;
  } | null;
  grants: CollaboratorGrantItem[];
  pending_requests: PendingEditRequestItem[];
}

export interface EditPermissionRequestResponse {
  request_id: string;
  status: string;
  already_can_edit?: boolean;
}

export interface ResolveEditRequestResponse {
  request_id: string;
  status: string;
  grant_scope?: 'canvas' | 'folder';
}

export interface NotificationsListResponse {
  items: NotificationItem[];
  unread_count?: number;
}

/* ==========================================================================
   Team Members & Invite Codes
   ========================================================================== */

export async function fetchTeamMembersApi(teamId: string): Promise<TeamMemberItem[]> {
  const res = await fetch(`${API_BASE}/teams/${encodeURIComponent(teamId)}/members`, {
    headers: authHeaders(),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '加载团队成员失败'));
  const data = await res.json();
  if (Array.isArray(data)) return data as TeamMemberItem[];
  if (Array.isArray(data?.members)) return data.members as TeamMemberItem[];
  if (Array.isArray(data?.items)) return data.items as TeamMemberItem[];
  return [];
}

export async function addTeamMemberApi(
  teamId: string,
  identifier: string,
): Promise<TeamMemberItem> {
  const res = await fetch(`${API_BASE}/teams/${encodeURIComponent(teamId)}/members`, {
    method: 'POST',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify({ identifier: identifier.trim() }),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '邀请成员失败'));
  const data = await res.json();
  return (data?.member ?? data) as TeamMemberItem;
}

export async function joinTeamByCodeApi(inviteCode: string): Promise<TeamItem> {
  const res = await fetch(`${API_BASE}/teams/join`, {
    method: 'POST',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify({ invite_code: inviteCode.trim() }),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '加入团队失败'));
  const data = await res.json();
  return (data?.team ?? data) as TeamItem;
}

export async function resetTeamInviteCodeApi(
  teamId: string,
): Promise<{ invite_code: string } & Partial<TeamItem>> {
  const res = await fetch(`${API_BASE}/teams/${encodeURIComponent(teamId)}/invite-code/reset`, {
    method: 'POST',
    headers: authHeaders(),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '重置邀请码失败'));
  return res.json();
}

export async function removeTeamMemberApi(
  teamId: string,
  memberUserId: string,
): Promise<void> {
  const res = await fetch(
    `${API_BASE}/teams/${encodeURIComponent(teamId)}/members/${encodeURIComponent(memberUserId)}`,
    {
      method: 'DELETE',
      headers: authHeaders(),
    },
  );
  if (!res.ok) throw new Error(await parseErrorMessage(res, '移除团队成员失败'));
}

/* ==========================================================================
   Edit Permission Requests & Grants
   ========================================================================== */

export async function requestEditPermissionApi(payload: {
  resource_type: 'canvas' | 'folder';
  resource_id: string;
  message?: string;
}): Promise<EditPermissionRequestResponse> {
  const res = await fetch(`${API_BASE}/permissions/requests`, {
    method: 'POST',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify({
      resource_type: payload.resource_type,
      resource_id: payload.resource_id,
      ...(payload.message !== undefined ? { message: payload.message } : {}),
    }),
  });
  if (!res.ok) {
    const err = new Error(await parseErrorMessage(res, '提交编辑权限申请失败')) as Error & {
      status?: number;
    };
    err.status = res.status;
    throw err;
  }
  const data = await res.json();
  return {
    request_id: String(data?.request_id ?? data?.id ?? ''),
    status: String(data?.status ?? 'pending'),
    already_can_edit: Boolean(data?.already_can_edit),
  };
}

export async function resolveEditRequestApi(
  requestId: string,
  payload: { action: 'approve' | 'reject'; grant_scope?: 'canvas' | 'folder' },
): Promise<ResolveEditRequestResponse> {
  const res = await fetch(
    `${API_BASE}/permissions/requests/${encodeURIComponent(requestId)}/resolve`,
    {
      method: 'POST',
      headers: authHeaders({ 'Content-Type': 'application/json' }),
      body: JSON.stringify(payload),
    },
  );
  if (!res.ok) throw new Error(await parseErrorMessage(res, '处理权限申请失败'));
  const data = await res.json();
  return {
    request_id: String(data?.request_id ?? requestId),
    status: String(data?.status ?? (payload.action === 'approve' ? 'approved' : 'rejected')),
    grant_scope: data?.grant_scope ?? payload.grant_scope,
  };
}

export async function fetchCollaboratorPermissionsApi(
  resourceType: 'canvas' | 'folder',
  resourceId: string,
): Promise<CollaboratorPermissionsResponse> {
  const qs = new URLSearchParams({
    resource_type: resourceType,
    resource_id: resourceId,
  });
  const res = await fetch(`${API_BASE}/permissions/collaborators?${qs.toString()}`, {
    headers: authHeaders(),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '加载协作者权限失败'));
  const data = await res.json();
  return {
    owner: data?.owner ?? null,
    grants: Array.isArray(data?.grants)
      ? (data.grants as CollaboratorGrantItem[])
      : Array.isArray(data?.collaborators)
        ? (data.collaborators as CollaboratorGrantItem[])
        : [],
    pending_requests: Array.isArray(data?.pending_requests)
      ? (data.pending_requests as PendingEditRequestItem[])
      : Array.isArray(data?.requests)
        ? (data.requests as PendingEditRequestItem[])
        : [],
  };
}

export async function grantEditPermissionApi(payload: {
  resource_type: 'canvas' | 'folder';
  resource_id: string;
  user_id: string;
}): Promise<CollaboratorGrantItem> {
  const res = await fetch(`${API_BASE}/permissions/grants`, {
    method: 'POST',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify(payload),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '授权成员编辑失败'));
  const data = await res.json();
  return (data?.grant ?? data) as CollaboratorGrantItem;
}

export async function revokeEditPermissionApi(grantId: string): Promise<void> {
  const res = await fetch(`${API_BASE}/permissions/grants/${encodeURIComponent(grantId)}`, {
    method: 'DELETE',
    headers: authHeaders(),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '收回编辑权限失败'));
}

/* ==========================================================================
   Notification Inbox
   ========================================================================== */

export async function fetchNotificationsApi(limit = 40): Promise<NotificationsListResponse> {
  const qs = new URLSearchParams({ limit: String(limit) });
  const res = await fetch(`${API_BASE}/notifications?${qs.toString()}`, {
    headers: authHeaders(),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '加载通知失败'));
  const data = await res.json();
  if (Array.isArray(data)) {
    return { items: data as NotificationItem[] };
  }
  return {
    items: Array.isArray(data?.items)
      ? (data.items as NotificationItem[])
      : Array.isArray(data?.notifications)
        ? (data.notifications as NotificationItem[])
        : [],
    unread_count:
      typeof data?.unread_count === 'number' ? data.unread_count : undefined,
  };
}

export async function fetchUnreadNotificationCountApi(): Promise<{ unread_count: number }> {
  const res = await fetch(`${API_BASE}/notifications/unread-count`, {
    headers: authHeaders(),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '获取未读通知数失败'));
  const data = await res.json();
  if (typeof data === 'number') return { unread_count: data };
  return {
    unread_count: Number(data?.unread_count ?? data?.count ?? 0) || 0,
  };
}

export async function markNotificationReadApi(notificationId: string): Promise<void> {
  const res = await fetch(
    `${API_BASE}/notifications/${encodeURIComponent(notificationId)}/read`,
    {
      method: 'POST',
      headers: authHeaders(),
    },
  );
  if (!res.ok) throw new Error(await parseErrorMessage(res, '标记通知已读失败'));
}

export async function markAllNotificationsReadApi(): Promise<void> {
  const res = await fetch(`${API_BASE}/notifications/read-all`, {
    method: 'POST',
    headers: authHeaders(),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '全部标记已读失败'));
}

export interface NotificationStreamEvent {
  type: 'notification.sync' | 'notification.updated' | 'notification.new';
  unread_count?: number;
  reason?: string;
}

export function subscribeNotificationStream(
  onEvent: (event: NotificationStreamEvent) => void,
  onError?: (err: unknown) => void,
): () => void {
  let closed = false;
  let activeController: AbortController | null = null;
  let retryTimer: number | null = null;

  const scheduleReconnect = (delayMs = 3000) => {
    if (closed || typeof window === 'undefined') return;
    if (!localStorage.getItem(TOKEN_STORAGE_KEY)) return;
    if (retryTimer !== null) {
      window.clearTimeout(retryTimer);
    }
    retryTimer = window.setTimeout(() => {
      retryTimer = null;
      void connect();
    }, delayMs);
  };

  const connect = async () => {
    if (closed) return;
    if (!localStorage.getItem(TOKEN_STORAGE_KEY)) return;

    const controller = new AbortController();
    activeController = controller;

    try {
      const res = await fetch(`${API_BASE}/notifications/stream`, {
        method: 'GET',
        headers: authHeaders({ Accept: 'text/event-stream' }),
        signal: controller.signal,
      });

      if (!res.ok || !res.body) {
        if (res.status === 401) {
          if (!closed && typeof window !== 'undefined' && localStorage.getItem(TOKEN_STORAGE_KEY)) {
            window.dispatchEvent(new CustomEvent('lumen:auth-unauthorized'));
          }
          return;
        }
        if (res.status === 403) {
          if (
            !closed &&
            res.headers.get('X-Lumen-Error-Code') === 'PASSWORD_CHANGE_REQUIRED' &&
            typeof window !== 'undefined'
          ) {
            window.dispatchEvent(new CustomEvent('lumen:password-change-required'));
          }
          return;
        }
        throw new Error(`Notification SSE status ${res.status}`);
      }

      const reader = res.body.getReader();
      const decoder = new TextDecoder('utf-8');
      let buffer = '';
      let currentEventName = '';

      while (!closed) {
        const { value, done } = await reader.read();
        if (done) break;
        buffer += decoder.decode(value, { stream: true });

        let newlineIdx = buffer.indexOf('\n');
        while (newlineIdx !== -1) {
          const rawLine = buffer.slice(0, newlineIdx);
          buffer = buffer.slice(newlineIdx + 1);
          newlineIdx = buffer.indexOf('\n');

          const line = rawLine.replace(/\r$/, '');
          if (!line) {
            currentEventName = '';
            continue;
          }
          if (line.startsWith(':')) {
            continue;
          }
          if (line.startsWith('event:')) {
            currentEventName = line.slice(6).trim();
            continue;
          }
          if (line.startsWith('data:')) {
            const rawJson = line.slice(5).trim();
            if (!rawJson) continue;
            try {
              const parsed = JSON.parse(rawJson) as Partial<NotificationStreamEvent>;
              const resolvedType =
                parsed.type ??
                (currentEventName === 'notification.sync' ||
                currentEventName === 'notification.updated' ||
                currentEventName === 'notification.new'
                  ? currentEventName
                  : undefined);
              if (
                resolvedType === 'notification.sync' ||
                resolvedType === 'notification.updated' ||
                resolvedType === 'notification.new'
              ) {
                onEvent({
                  type: resolvedType,
                  unread_count:
                    typeof parsed.unread_count === 'number' ? parsed.unread_count : undefined,
                  reason: typeof parsed.reason === 'string' ? parsed.reason : undefined,
                });
              }
            } catch {
              // ignore malformed SSE data frame
            }
          }
        }
      }

      if (!closed) {
        scheduleReconnect(2500);
      }
    } catch (err) {
      if (closed || controller.signal.aborted) return;
      onError?.(err);
      scheduleReconnect(4000);
    }
  };

  void connect();

  return () => {
    closed = true;
    if (retryTimer !== null && typeof window !== 'undefined') {
      window.clearTimeout(retryTimer);
      retryTimer = null;
    }
    if (activeController) {
      activeController.abort();
      activeController = null;
    }
  };
}
