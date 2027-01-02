import type { UserPreferencesData } from '@/types/canvas';
import { API_BASE, authHeaders, parseErrorMessage } from './client';

export interface AuthUser {
  id: string;
  username: string;
  nickname: string;
  email?: string | null;
  phone?: string | null;
  avatar_url?: string | null;
  preferences?: UserPreferencesData;
  is_admin?: boolean;
  must_change_password?: boolean;
}

export interface AuthResponse {
  access_token: string;
  token_type: string;
  user: AuthUser;
}

export async function registerUser(payload: {
  nickname: string;
  username: string;
  password: string;
  email?: string;
  phone?: string;
}): Promise<AuthResponse> {
  const res = await fetch(`${API_BASE}/auth/register`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      nickname: payload.nickname,
      username: payload.username,
      password: payload.password,
      email: payload.email?.trim() || null,
      phone: payload.phone?.trim() || null,
    }),
  });
  if (!res.ok) {
    throw new Error(await parseErrorMessage(res, '注册失败，请检查输入信息'));
  }
  return res.json();
}

export async function loginUser(username: string, password: string): Promise<AuthResponse> {
  const res = await fetch(`${API_BASE}/auth/login`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ username, password }),
  });
  if (!res.ok) {
    throw new Error(await parseErrorMessage(res, '登录失败，请检查用户名和密码'));
  }
  return res.json();
}

export interface HttpStatusError extends Error {
  status?: number;
}

export async function fetchCurrentUser(): Promise<AuthUser> {
  const res = await fetch(`${API_BASE}/auth/me`, {
    headers: authHeaders(),
  });
  if (!res.ok) {
    const fallback =
      res.status === 401 ? 'Unauthorized' : `获取用户信息失败 (${res.status})`;
    const err = new Error(await parseErrorMessage(res, fallback)) as HttpStatusError;
    err.status = res.status;
    throw err;
  }
  return res.json();
}

export async function updateUserPreferencesApi(
  patch: UserPreferencesData,
): Promise<AuthUser> {
  const res = await fetch(`${API_BASE}/auth/preferences`, {
    method: 'PATCH',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify(patch),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '保存偏好设置失败'));
  return res.json();
}

export async function updateUserProfileApi(patch: {
  nickname?: string;
  email?: string;
  phone?: string;
  bio?: string;
  avatar_url?: string;
}): Promise<AuthUser> {
  const res = await fetch(`${API_BASE}/auth/profile`, {
    method: 'PATCH',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify(patch),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '保存个人资料失败'));
  return res.json();
}

export async function uploadUserAvatarApi(
  file: File | Blob,
  filename = 'avatar.webp',
): Promise<AuthUser> {
  const form = new FormData();
  if (file instanceof File) {
    form.append('file', file);
  } else {
    form.append('file', file, filename);
  }
  const res = await fetch(`${API_BASE}/auth/avatar`, {
    method: 'POST',
    headers: authHeaders(),
    body: form,
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '上传头像失败'));
  return res.json();
}

export async function deleteUserAvatarApi(): Promise<AuthUser> {
  const res = await fetch(`${API_BASE}/auth/avatar`, {
    method: 'DELETE',
    headers: authHeaders(),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '恢复默认头像失败'));
  return res.json();
}

export async function changePasswordApi(payload: {
  current_password: string;
  new_password: string;
}): Promise<AuthResponse> {
  const res = await fetch(`${API_BASE}/auth/change-password`, {
    method: 'POST',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify(payload),
  });
  if (!res.ok) {
    const error: HttpStatusError = new Error(await parseErrorMessage(res, '修改密码失败，请检查当前密码'));
    error.status = res.status;
    throw error;
  }
  return res.json();
}
