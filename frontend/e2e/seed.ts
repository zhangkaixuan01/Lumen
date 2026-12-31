import { randomUUID } from 'node:crypto';
import { expect, type Page, type APIRequestContext } from '@playwright/test';

export async function seed(page: Page, request: APIRequestContext) {
  const newUser = async (nick: string) => {
    const s = await request.post('/api/v1/auth/register', {
      data: { username: 'rc' + nick + randomUUID().replaceAll('-', '').slice(0, 13), nickname: nick, password: 'TestReviewFixture2026' },
    });
    expect(s.ok()).toBeTruthy();
    return s.json();
  };
  const me = await newUser('Alpha');
  const headers = { Authorization: 'Bearer ' + me.access_token };
  await page.goto('/');
  await page.evaluate(({ access_token, user }) => {
    localStorage.setItem('lumen_access_token', access_token);
    localStorage.setItem('lumen_auth_user', JSON.stringify(user));
  }, me);
  const { id } = await (
    await request.post('/api/v1/canvases', { headers, data: { title: 'Review' } })
  ).json();
  const route = '/api/v1/canvases/' + id;
  const create = async (data: Record<string, unknown>) => {
    const response = await request.post(route + '/nodes', {
      headers,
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
