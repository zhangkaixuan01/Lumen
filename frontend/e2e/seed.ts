import { randomUUID } from 'node:crypto';
import { expect, type Page, type APIRequestContext } from '@playwright/test';

// Parallel workers can register in the same millisecond.
export function testUsername(prefix: string) {
  return prefix + randomUUID().replaceAll('-', '').slice(0, 13);
}

export async function seed(page: Page, request: APIRequestContext) {
  // Keep short-lived setup writes off pooled proxy connections. Never retry a
  // create on timeout, since it may already have committed on the server.
  const setup = { timeout: 12_000, headers: { Connection: 'close' } };
  const newUser = async (nick: string) => {
    const s = await request.post('/api/v1/auth/register', {
      ...setup,
      data: { username: testUsername('rc' + nick), nickname: nick, password: 'TestReviewFixture2026' },
    });
    expect(s.status()).toBe(201);
    return s.json();
  };
  const me = await newUser('Alpha');
  const headers = { Authorization: 'Bearer ' + me.access_token };
  await page.goto('/');
  await page.evaluate(({ access_token, user }) => {
    localStorage.setItem('lumen_access_token', access_token);
    localStorage.setItem('lumen_auth_user', JSON.stringify(user));
  }, me);
  const write = { ...setup, headers: { ...setup.headers, ...headers } };
  const canvas = await request.post('/api/v1/canvases', { ...write, data: { title: 'Review' } });
  expect(canvas.ok()).toBeTruthy();
  const { id } = await canvas.json();
  const route = '/api/v1/canvases/' + id;
  const create = async (data: Record<string, unknown>) => {
    const response = await request.post(route + '/nodes', {
      ...write,
      data: { node_type: 'text', position_x: 120, position_y: 120, status: 'done', ...data },
    });
    expect(response.ok()).toBeTruthy();
    return response.json();
  };
  const go = async () => {
    await page.goto('/?view=editor#canvas/' + id);
    await expect(
      page.getByRole('main').getByRole('button', { name: 'Review', exact: true }),
    ).toBeVisible();
  };
  const card = (id: string) => page.locator('.react-flow__node[data-id="' + id + '"]');
  return { go, card, create, newUser, me, headers, route };
}
