import type {
  CollaboratorGrantItem,
  NotificationItem,
  PendingEditRequestItem,
  TeamItem,
  TeamMemberItem,
} from '@/types/canvas';
import { API_BASE, authHeaders, parseErrorMessage, currentSessionToken } from './client';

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
  grant_scope?: 'canvas' | 'folder' | null;
}

export interface NotificationCursor {
  before_id: string;
  before_created_at: string;
}

export interface NotificationsListResponse {
  next_cursor?: NotificationCursor | null;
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
  payload: { action: 'approve' | 'reject'; grant_scope?: 'canvas' | 'folder'; expected_folder_id?: string },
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
  if (data?.status !== 'approved' && data?.status !== 'rejected') {
    throw new Error('无法确认审批结果，请刷新后核对');
  }
  const scope = data.grant_scope ?? data.resolved_scope;
  return {
    request_id: String(data.request_id ?? requestId),
    status: data.status,
    grant_scope: data.status === 'approved' && (scope === 'canvas' || scope === 'folder') ? scope : null,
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

export async function fetchNotificationsApi(
  limit = 40,
  opts?: { cursor?: NotificationCursor | null; unreadOnly?: boolean },
): Promise<NotificationsListResponse> {
  const qs = new URLSearchParams({ limit: String(limit), ...opts?.cursor });
  if (opts?.unreadOnly) qs.set('unread_only', 'true');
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
    next_cursor: data?.next_cursor?.before_id && data.next_cursor.before_created_at
      ? data.next_cursor : null,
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

const NOTIFICATION_SSE_READ_WATCHDOG_MS = 55_000;

export function subscribeNotificationStream(
  onEvent: (event: NotificationStreamEvent) => void,
  onError?: (err: unknown) => void,
): () => void {
  let closed = false;
  let activeController: AbortController | null = null;
  let activeReader: ReadableStreamDefaultReader<Uint8Array> | null = null;
  let retryTimer: number | null = null;
  let retryAttempt = 0;
  let connectGen = 0;

  const clearRetryTimer = () => {
    if (retryTimer !== null && typeof window !== 'undefined') {
      window.clearTimeout(retryTimer);
      retryTimer = null;
    }
  };

  const cleanupActiveTransport = () => {
    const readerToCancel = activeReader;
    activeReader = null;
    if (readerToCancel) {
      void readerToCancel.cancel().catch(() => {});
    }
    if (activeController) {
      activeController.abort();
      activeController = null;
    }
  };

  const scheduleReconnect = (gen: number) => {
    if (closed || gen !== connectGen || typeof window === 'undefined') return;
    if (!currentSessionToken()) return;
    clearRetryTimer();
    const delayMs = Math.min(15_000, 1500 * 2 ** Math.min(retryAttempt, 4));
    retryAttempt += 1;
    retryTimer = window.setTimeout(() => {
      retryTimer = null;
      void connect();
    }, delayMs);
  };

  const connect = async () => {
    if (closed) return;
    if (!currentSessionToken()) return;

    const gen = ++connectGen;
    clearRetryTimer();
    cleanupActiveTransport();

    const controller = new AbortController();
    activeController = controller;
    let reader: ReadableStreamDefaultReader<Uint8Array> | null = null;
    let watchdogTimer: number | null = null;
    let watchdogTimedOut = false;

    const clearWatchdog = () => {
      if (watchdogTimer !== null && typeof window !== 'undefined') {
        window.clearTimeout(watchdogTimer);
        watchdogTimer = null;
      }
    };

    const armWatchdog = () => {
      clearWatchdog();
      if (typeof window === 'undefined' || closed || gen !== connectGen) return;
      watchdogTimer = window.setTimeout(() => {
        watchdogTimer = null;
        if (closed || gen !== connectGen) return;
        watchdogTimedOut = true;
        const r = reader;
        if (activeReader === r) {
          activeReader = null;
        }
        if (r) {
          void r.cancel().catch(() => {});
        }
        controller.abort();
      }, NOTIFICATION_SSE_READ_WATCHDOG_MS);
    };

    try {
      watchdogTimedOut = false;
      armWatchdog();
      const res = await fetch(`${API_BASE}/notifications/stream`, {
        method: 'GET',
        headers: authHeaders({ Accept: 'text/event-stream' }),
        cache: 'no-store',
        signal: controller.signal,
      });

      if (closed || gen !== connectGen) {
        void res.body?.cancel().catch(() => {});
        return;
      }

      if (res.status === 401) {
        void res.body?.cancel().catch(() => {});
        if (!closed && typeof window !== 'undefined' && currentSessionToken()) {
          window.dispatchEvent(new CustomEvent('lumen:auth-unauthorized'));
        }
        return;
      }
      if (res.status === 403) {
        void res.body?.cancel().catch(() => {});
        if (
          !closed &&
          res.headers.get('X-Lumen-Error-Code') === 'PASSWORD_CHANGE_REQUIRED' &&
          typeof window !== 'undefined'
        ) {
          window.dispatchEvent(new CustomEvent('lumen:password-change-required'));
        }
        return;
      }

      const contentType = (res.headers.get('content-type') || '').toLowerCase();
      if (!res.ok || !res.body || !contentType.includes('text/event-stream')) {
        void res.body?.cancel().catch(() => {});
        throw new Error(`Notification SSE status ${res.status}`);
      }

      retryAttempt = 0;
      reader = res.body.getReader();
      activeReader = reader;
      const decoder = new TextDecoder('utf-8');
      let buffer = '';
      let currentEventName = '';
      let dataLines: string[] = [];

      const dispatchFrame = () => {
        const frameEventName = currentEventName;
        const frameData = dataLines;
        currentEventName = '';
        dataLines = [];

        if (frameData.length === 0) return;
        const rawJson = frameData.join('\n').trim();
        if (!rawJson) return;
        try {
          const parsed = JSON.parse(rawJson) as Partial<NotificationStreamEvent>;
          const resolvedType =
            parsed.type ??
            (frameEventName === 'notification.sync' ||
            frameEventName === 'notification.updated' ||
            frameEventName === 'notification.new'
              ? frameEventName
              : undefined);
          if (
            resolvedType === 'notification.sync' ||
            resolvedType === 'notification.updated' ||
            resolvedType === 'notification.new'
          ) {
            if (closed || gen !== connectGen) return;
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
      };

      armWatchdog();
      while (!closed && gen === connectGen) {
        const { value, done } = await reader.read();
        armWatchdog();
        if (done) break;
        if (closed || gen !== connectGen) break;

        buffer += decoder.decode(value, { stream: true });
        let cursor = 0;
        let newlineIdx = buffer.indexOf('\n', cursor);
        while (newlineIdx !== -1) {
          const rawLine = buffer.slice(cursor, newlineIdx);
          cursor = newlineIdx + 1;
          newlineIdx = buffer.indexOf('\n', cursor);

          const line = rawLine.endsWith('\r') ? rawLine.slice(0, -1) : rawLine;
          if (line === '') {
            dispatchFrame();
            continue;
          }
          if (line.startsWith(':')) {
            continue;
          }
          const colonIdx = line.indexOf(':');
          const field = colonIdx === -1 ? line : line.slice(0, colonIdx);
          const rawVal = colonIdx === -1 ? '' : line.slice(colonIdx + 1);
          const val = rawVal.startsWith(' ') ? rawVal.slice(1) : rawVal;

          if (field === 'event') {
            currentEventName = val.trim();
          } else if (field === 'data') {
            dataLines.push(val);
          }
        }
        if (cursor > 0) {
          buffer = buffer.slice(cursor);
        }
      }

      clearWatchdog();
      if (!closed && gen === connectGen) {
        scheduleReconnect(gen);
      }
    } catch (err) {
      clearWatchdog();
      if (
        closed ||
        gen !== connectGen ||
        (controller.signal.aborted && !watchdogTimedOut)
      ) {
        return;
      }
      onError?.(err);
      scheduleReconnect(gen);
    } finally {
      clearWatchdog();
      if (activeReader === reader) {
        activeReader = null;
      }
      if (reader && (closed || gen !== connectGen || watchdogTimedOut)) {
        void reader.cancel().catch(() => {});
      }
      if (activeController === controller) {
        activeController = null;
      }
    }
  };

  void connect();

  return () => {
    closed = true;
    connectGen += 1;
    clearRetryTimer();
    cleanupActiveTransport();
  };
}
