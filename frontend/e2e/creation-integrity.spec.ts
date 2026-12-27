import { test, expect, type Page, type APIRequestContext } from '@playwright/test';
test.beforeEach(async ({ baseURL }) => {
  if (!baseURL || !/^http:\/\/127\.0\.0\.1:\d+$/.test(baseURL) || process.env.APP_ENV !== 'test')
    throw Error('需要隔离测试环境');
});
test.use({ viewport: { width: 1440, height: 900 } });
async function seed(page: Page, request: APIRequestContext) {
  const newUser = async (nick: string) => {
    const s = await request.post('/api/v1/auth/register', {
      data: { username: 'rc' + nick + Date.now(), nickname: nick, password: 'TestReviewFixture2026' },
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

test('a session change closes stale settings without writing either profile', async ({ page, request, context }) => {
  const { go, newUser, me } = await seed(page, request);
  await go();
  const more = page.getByRole('button', { name: '更多画布操作' });
  if (await more.isVisible()) await more.click();
  await page.getByRole('button', { name: 'Alpha', exact: true }).click();
  await page.getByRole('button', { name: '设置', exact: true }).first().click();
  const dialog = page.getByRole('dialog', { name: '设置' });
  await dialog.getByPlaceholder('你的显示昵称').fill('AlphaEdit');
  const beta = await newUser('Beta');
  const tab2 = await context.newPage();
  await tab2.goto(page.url());
  const more2 = tab2.getByRole('button', { name: '更多画布操作' });
  await expect(
    tab2.getByRole('main').getByRole('button', { name: 'Review', exact: true }),
  ).toBeVisible();
  if (await more2.isVisible()) await more2.click();
  await tab2.getByRole('button', { name: 'Alpha', exact: true }).click();
  await tab2.getByRole('button', { name: '设置', exact: true }).first().click();
  await tab2.getByRole('button', { name: '退出登录', exact: true }).click();
  await tab2.getByText('确定退出当前账号吗？').waitFor();
  await tab2.getByRole('button', { name: '退出登录', exact: true }).last().click();
  await tab2.waitForFunction(() => !localStorage.getItem('lumen_access_token'));
  await tab2.goto('/#login');
  await tab2.getByPlaceholder('输入用户名').fill(beta.user.username);
  await tab2.getByPlaceholder('输入密码').fill('TestReviewFixture2026');
  await tab2.getByRole('button', { name: '登录', exact: true }).click();
  await tab2.waitForFunction(() => !!localStorage.getItem('lumen_access_token'));
  await page.bringToFront();
  await expect(dialog).toBeHidden();
  for (const { access_token, user } of [me, beta]) {
    const res = await request.get('/api/v1/auth/me', {
      headers: { Authorization: 'Bearer ' + access_token },
    });
    expect(res.ok()).toBeTruthy();
    expect((await res.json()).nickname).toBe(user.nickname);
  }
});

test('watermark only preference', async ({ page, request }) => {
  const { go, route, headers } = await seed(page, request);
  const pref = await request.patch('/api/v1/auth/preferences', {
    headers,
    data: { generation_mode: 'smart' },
  });
  const can = await request.patch(route, { headers, data: { settings: { generation_mode: 'auto' } } });
  expect(pref.ok()).toBeTruthy();
  expect((await can.json()).settings.generation_mode).toBe('auto');
  await go();
  const more = page.getByRole('button', { name: '更多画布操作' });
  if (await more.isVisible()) await more.click();
  await page.getByRole('button', { name: 'Alpha', exact: true }).click();
  await page.getByRole('button', { name: '设置', exact: true }).first().click();
  const dialog = page.getByRole('dialog', { name: '设置' });
  await dialog.getByText('偏好', { exact: true }).click();
  await dialog.getByLabel('附加 AI 水印').click();
  const saved = page.waitForResponse('**/auth/preferences');
  await dialog.getByRole('button', { name: '保存', exact: true }).click();
  const result = await saved;
  expect(result.ok()).toBeTruthy();
  expect(result.request().postDataJSON()).not.toHaveProperty('generation_mode');
  const user = await (await request.get('/api/v1/auth/me', { headers })).json();
  expect(user.preferences.ai_watermark).toBe(true);
  expect((await (await request.get(route, { headers })).json()).settings.generation_mode).toBe('auto');
  expect(user.preferences.generation_mode).toBe('smart');
});

test('text versions edit survives', async ({ page, request }) => {
  const { go, create, card } = await seed(page, request);
  const { id } = await create({
    title: 'MyText',
    output: {
      text: 'baseline',
      active_version: 2,
      active_version_id: 'tx2',
      versions: [
        { id: 'tx1', version: 1, text: 'first' },
        { id: 'tx2', version: 2, text: 'baseline' },
      ],
    },
  });
  await go();
  const target = card(id);
  await target.getByText('baseline', { exact: true }).first().dblclick();
  await page.locator('[contenteditable="true"]:visible').last().fill('EditedText');
  const close = page.getByRole('button', { name: /返回画布/ });
  await close.click();
  await expect(close).not.toBeVisible();
  await page.reload();
  await expect(target).toContainText('EditedText');
  for (const [version, text] of [[1, 'first'], [2, 'EditedText']] as const) {
    await target.hover();
    await target.getByTitle(/切换历史版本/).click();
    const button = page.getByRole('button', { name: new RegExp('^v' + version + ' ·') });
    await expect(button).toBeVisible();
    const [res] = await Promise.all([
      page.waitForResponse((r) => r.request().method() === 'PATCH' &&
        new URL(r.url()).pathname.endsWith('/nodes/' + id) &&
        r.request().postDataJSON().output?.active_version === version),
      button.click(),
    ]);
    expect(res.ok()).toBeTruthy();
    expect((await res.json()).output.text).toBe(text);
    await expect(target).toContainText(text);
  }
  await page.reload();
  await expect(target).toBeVisible();
  await expect(target).toContainText('EditedText');
});

test('detached node survives group deletion', async ({ page, request }) => {
  const { go, create, card } = await seed(page, request);
  const child = await create({ title: 'Child', output: { text: 'childbody' } });
  const group = await create({
    title: 'Group',
    position_x: 10,
    position_y: 0,
    width: 660,
    height: 490,
    config: { is_group: true, member_node_ids: [child.id] },
  });
  await go();
  await card(child.id).getByText('childbody', { exact: true }).first().click({ button: 'right' });
  const changed = page.waitForResponse(
    (r) => r.url().includes('/nodes') && r.request().method() === 'PATCH',
  );
  await page.getByText('移出当前分组', { exact: true }).click();
  expect((await changed).ok()).toBeTruthy();
  await card(group.id).click({ position: { x: 46, y: 46 } });
  const del = page.getByRole('button', { name: '删除', exact: true });
  await expect(del).toBeVisible({ timeout: 3500 });
  const removal = page.waitForResponse('**/nodes/batch-delete');
  await del.click();
  expect((await removal).ok()).toBeTruthy();
  await expect(card(group.id)).toHaveCount(0);
  await page.reload();
  await expect(
    page.getByRole('main').getByRole('button', { name: 'Review', exact: true }),
  ).toBeVisible();
  await expect(card(child.id)).toBeVisible({ timeout: 1800 });
});

test('copy paste then delete original edges', async ({ page, request }) => {
  const { go, create, card, route, headers } = await seed(page, request);
  const a = await create({ title: 'Alpha', output: { text: 'foo' } });
  const b = await create({ title: 'Beta', output: { text: 'bar' }, position_x: 550 });
  const link = await request.post(route + '/edges', {
    headers,
    data: { source_node_id: a.id, target_node_id: b.id },
  });
  expect(link.ok()).toBeTruthy();
  const orig = (await link.json()).id;
  await go();
  await expect(card(a.id)).toBeVisible();
  await page.getByRole('button', { name: '适应画布', exact: true }).click();
  // Wait for the fit animation before reading mouse coordinates.
  await page.waitForTimeout(650);
  const left = await card(a.id).boundingBox(),
    right = await card(b.id).boundingBox();
  if (!left || !right) throw new Error('Canvas nodes disappeared before selection');
  await page.mouse.move(left.x - 12, left.y - 14);
  await page.mouse.down();
  await page.mouse.move(right.x + right.width - 12, right.y + right.height - 10, { steps: 12 });
  await page.mouse.up();
  await expect(page.locator('.react-flow__node.selected')).toHaveCount(2);
  await page.keyboard.press('ControlOrMeta+c');
  await page.keyboard.press('ControlOrMeta+v');
  await expect(page.locator('.react-flow__node')).toHaveCount(4);
  await expect
    .poll(async () => (await (await request.get(route, { headers })).json()).edges.length)
    .toBe(2);
  await page.keyboard.press('Delete');
  const fetch = async () => await (await request.get(route, { headers })).json();
  await expect.poll(async () => (await fetch()).nodes.length).toBe(2);
  const result = await fetch();
  expect(result.edges.map((edge: { id: string }) => edge.id)).toEqual([orig]);
  expect(result.nodes.map((node: { id: string }) => node.id).sort()).toEqual([a.id, b.id].sort());
});

for (const count of [1, 2]) {
  test(`cleanup of ${count} drafts stops atomically if a collaborator saves one`, async ({ page, request }) => {
    const { go, create, card, route, headers } = await seed(page, request);
    const a = await create({ title: '文本 1', status: 'idle' });
    if (count === 2) await create({ title: '文本 2', status: 'idle', position_x: 540 });
    await go();
    await expect(card(a.id)).toBeVisible();
    await page.getByTitle(/查看草稿与未引用节点/).click();
    await page.getByRole('button', { name: `删除所选 (${count})` }).click();

    // Delay only the browser's deletion. The second writer commits to the real server first.
    const release = Promise.withResolvers<void>();
    await page.route('**/nodes/batch-delete', async (r) => {
      await release.promise;
      await r.continue();
    });
    const pending = page.waitForRequest('**/nodes/batch-delete');
    const done = page.waitForResponse('**/nodes/batch-delete');
    await page.getByRole('button', { name: '确认删除', exact: true }).click();
    try {
      const body = (await pending).postDataJSON();
      expect(body.force).toBe(false);
      expect(body.expected.purpose).toBe('cleanup');
      const patch = await request.patch(route + '/nodes/' + a.id, {
        headers,
        data: { config: { locked: true }, output: { text: 'saved while pending' } },
      });
      expect(patch.ok()).toBeTruthy();
    } finally {
      release.resolve();
    }
    expect((await done).status()).toBe(409);
    const detail = await (await request.get(route, { headers })).json();
    expect(detail.nodes).toHaveLength(count);
    expect(detail.nodes).toContainEqual(expect.objectContaining({
      id: a.id,
      config: expect.objectContaining({ locked: true }),
      output: expect.objectContaining({ text: 'saved while pending' }),
    }));
    await expect(card(a.id)).toContainText('saved while pending');
  });
}

test('voice cleanup stays retryable after a cloud failure and settings reload', async ({ page, request }) => {
  const { go } = await seed(page, request);
  const clone = {
    id: 'test-voice', provider: 'dashscope', target_model: 'cosyvoice-v3-flash',
    name: 'Fixture Voice', vendor_voice_id: 'vendor-test',
  };
  let attempts = 0;
  await page.route('**/voice-clones**', async (route) => {
    if (route.request().method() === 'DELETE') {
      expect(new URL(route.request().url()).pathname).toBe('/api/v1/voice-clones/test-voice');
      attempts++;
      await route.fulfill({ json: attempts === 1
        ? { ...clone, status: 'delete_pending', vendor_deleted: false, warning: '请稍后重试' }
        : { ...clone, status: 'deleted', vendor_deleted: true },
      });
      return;
    }
    const cleanup = new URL(route.request().url()).searchParams.get('include_cleanup');
    const show = attempts === 0 || (attempts === 1 && cleanup === 'true');
    const items = show ? [{ ...clone, status: attempts ? 'delete_pending' : 'ready' }] : [];
    await route.fulfill({ json: { items, total: items.length } });
  });
  const dialog = page.getByRole('dialog', { name: '设置' });
  async function settings() {
    await go();
    const more = page.getByRole('button', { name: '更多画布操作' });
    if (await more.isVisible()) await more.click();
    await page.getByRole('button', { name: 'Alpha', exact: true }).click();
    await page.getByRole('button', { name: '设置', exact: true }).first().click();
    await dialog.getByRole('tab', { name: '模型服务', exact: true }).click();
    await expect(dialog.getByText(clone.name, { exact: true })).toBeVisible();
  }
  await settings();
  await dialog.getByTitle('删除复刻音色并释放配额').click();
  await dialog.getByRole('button', { name: '确认删除', exact: true }).click();
  await expect(dialog.getByText('云端待清理')).toBeVisible();
  await page.reload();
  await settings();
  await dialog.getByTitle('重试云端清理').click();
  await dialog.getByRole('button', { name: '重试云端清理', exact: true }).click();
  await expect(dialog.getByText(clone.name, { exact: true })).toHaveCount(0);
  expect(attempts).toBe(2);
});

test('upload to an empty node survives undo, redo and reload without a phantom file', async ({ page, request }) => {
  const { go, create, card, route, headers } = await seed(page, request);
  const { id } = await create({ node_type: 'image', status: 'idle', title: 'Upload history' });
  await go();
  const target = card(id);
  await expect(target).toBeVisible();
  const file = { name: 'source.png', mimeType: 'image/png', buffer: await target.screenshot() };
  const readNode = async () => {
    const response = await request.get(route, { headers });
    expect(response.ok()).toBeTruthy();
    return (await response.json()).nodes.find((node: { id: string }) => node.id === id);
  };
  await target.locator('input[type="file"]').setInputFiles(file);
  await expect.poll(async () => (await readNode()).output?.url).toBeTruthy();
  const uploaded = (await readNode()).output;
  expect(uploaded.versions).toHaveLength(1);
  // Leave the auto-focused chat composer. Its native undo belongs to the draft.
  const fit = page.getByRole('button', { name: '适应画布', exact: true });
  await fit.click();
  await fit.focus();
  await expect(fit).toBeFocused();
  await page.keyboard.press('ControlOrMeta+z');
  await expect.poll(async () => (await readNode()).output).toEqual({});
  await page.keyboard.press('ControlOrMeta+Shift+z');
  await expect.poll(async () => (await readNode()).output?.url).toBe(uploaded.url);
  await page.keyboard.press('ControlOrMeta+z');
  await expect.poll(async () => (await readNode()).output).toEqual({});
  await page.reload();
  await expect(target).toBeVisible();
  expect((await readNode()).output).toEqual({});
});
