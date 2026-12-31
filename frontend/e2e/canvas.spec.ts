import { test, expect } from '@playwright/test';

test('two independent editors see rename, undo and full version recovery', async ({
  browser,
  request,
  baseURL,
}) => {
  const username = 'e2e' + Date.now();
  const signup = await request.post('/api/v1/auth/register', {
    data: { username, nickname: '回归测试', password: 'sample-local-password' },
  });
  expect(signup.ok()).toBeTruthy();
  const { access_token: token } = await signup.json();
  const headers = { Authorization: 'Bearer ' + token };
  const teammate = 'peer' + Date.now();
  const second = await request.post('/api/v1/auth/register', {
    data: { username: teammate, nickname: '协作测试', password: 'sample-local-password' },
  });
  expect(second.ok()).toBeTruthy();
  const { user: member } = await second.json();
  const team = await request.post('/api/v1/teams', { headers, data: { name: '回归团队' } });
  const { id: teamId } = await team.json();
  const invite = await request.post('/api/v1/teams/' + teamId + '/members', {
    headers,
    data: { identifier: teammate },
  });
  expect(invite.ok()).toBeTruthy();
  const { id } = await (
    await request.post('/api/v1/canvases', {
      headers,
      data: { title: '双端回归', space_type: 'team', team_id: teamId },
    })
  ).json();
  const grant = await request.post('/api/v1/permissions/grants', {
    headers,
    data: { resource_type: 'canvas', resource_id: id, user_id: member.id },
  });
  expect(grant.ok()).toBeTruthy();
  const base = '/api/v1/canvases/' + id;
  const { id: nodeId } = await (
    await request.post(base + '/nodes', {
      headers,
      data: {
        node_type: 'text',
        title: '初始标题',
        status: 'done',
        position_x: 100,
        position_y: 130,
        config: { prompt: '初始提示词' },
        output: {
          versions: [1, 2, 3].map((version) => ({ version, text: 'v' + version })),
          active_version: 3,
          text: 'v3',
        },
      },
    })
  ).json();
  const newer = await request.post(base + '/nodes', {
    headers,
    data: { node_type: 'text', title: '稍后创建', position_x: 460, position_y: 130 },
  });
  expect(newer.ok()).toBeTruthy();
  const contexts = await Promise.all([browser.newContext(), browser.newContext()]);
  try {
    const [a, b] = await Promise.all(
      contexts.map(async (context, index) => {
        const page = await context.newPage();
        await page.goto(baseURL + '/#canvas/' + id);
        await page.getByPlaceholder('输入用户名').fill(index === 0 ? username : teammate);
        await page.getByPlaceholder('输入密码').fill('sample-local-password');
        await page.getByRole('button', { name: '登录', exact: true }).click();
        await expect(page.getByText('初始标题', { exact: true }).first()).toBeVisible();
        return page;
      }),
    );
    const selector = '.react-flow__node[data-id="' + nodeId + '"]';
    const card = a.locator(selector);
    await b.keyboard.press('ControlOrMeta+k');
    const search = b.getByRole('dialog', { name: '搜索画布节点' });
    await search.getByRole('checkbox', { name: '最近操作优先' }).check();
    const firstHit = search.locator('button[data-index="0"]');
    await expect(firstHit).toContainText('稍后创建');
    await card.getByText('初始标题', { exact: true }).dblclick();
    const editor = card.locator('input:focus');
    await editor.fill('已改名');
    await editor.press('Enter');
    await expect(b.locator(selector)).toContainText('已改名');
    await expect(firstHit).toContainText('已改名');
    await b.keyboard.press('Escape');
    await expect(search).toHaveCount(0);
    await a.keyboard.press('Control+z');
    await expect(b.locator(selector)).toContainText('初始标题');
    await card.getByText('初始标题', { exact: true }).click();
    await a.keyboard.press('Delete');
    await expect(b.locator(selector)).toHaveCount(0);
    await a.keyboard.press('Control+z');
    await expect(b.locator(selector)).toContainText('初始标题');
    await a.keyboard.press('Control+Shift+z');
    await expect(b.locator(selector)).toHaveCount(0);
    await a.keyboard.press('Control+z');
    await expect(b.locator(selector)).toContainText('初始标题');
    await b.reload();
    await expect(b.locator(selector)).toContainText('初始标题');
    const versions = await request.get(base + '/nodes/' + nodeId + '/versions', { headers });
    expect((await versions.json()).total).toBe(3);

    await contexts[1].setOffline(true);
    await card.getByText('初始标题', { exact: true }).dblclick();
    await editor.fill('重连后标题');
    const committed = a.waitForResponse(
      (r) => r.request().method() === 'PATCH' && r.url().endsWith('/nodes/' + nodeId),
    );
    await editor.press('Enter');
    expect((await committed).ok()).toBeTruthy();
    // The live stream can deliver the new title before the reconnect snapshot.
    // Finish that read before testing the separate reconciliation after a rejected undo.
    const reconnected = b.waitForResponse((r) => r.url().includes(base + '/bootstrap') && r.ok());
    await contexts[1].setOffline(false);
    expect(await (await reconnected).finished()).toBeNull();
    await expect(b.locator(selector)).toContainText('重连后标题');

    // Both editors start with the same title. A must not overwrite B on blur.
    await card.getByText('重连后标题', { exact: true }).dblclick();
    await editor.fill('过期编辑');
    await b.locator(selector).getByText('重连后标题', { exact: true }).dblclick();
    const otherEditor = b.locator(selector).locator('input:focus');
    await otherEditor.fill('协作端已提交');
    const saved = b.waitForResponse(
      (r) => r.request().method() === 'PATCH' && r.url().endsWith('/nodes/' + nodeId),
    );
    await otherEditor.press('Enter');
    expect((await saved).ok()).toBeTruthy();
    await expect(b.locator(selector)).toContainText('协作端已提交');
    await editor.press('Enter');
    await expect(card).toContainText('协作端已提交');

    // Keep one undo request in flight while the editor queues redo, then reject the undo.
    let release!: () => void;
    const hold = new Promise<void>((resolve) => {
      release = resolve;
    });
    let writes = 0;
    await b.route('**/nodes/' + nodeId, async (route) => {
      if (route.request().method() !== 'PATCH') return route.continue();
      writes++;
      await hold;
      await route.fulfill({ status: 409, json: { detail: 'conflict' } });
    });
    await b.keyboard.press('Control+z');
    await expect.poll(() => writes).toBe(1);
    await expect(b.locator(selector)).toContainText('重连后标题');
    await b.keyboard.press('Control+Shift+z');
    const synced = b.waitForResponse((r) => r.url().includes(base + '/bootstrap') && r.ok());
    release();
    await synced;
    expect(writes).toBe(1);
    await expect(b.locator(selector)).toContainText('协作端已提交');
  } finally {
    await Promise.all(contexts.map((c) => c.close()));
  }
});
