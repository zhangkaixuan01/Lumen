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

test('public share survives the loading transition, refresh, revoked access, retry and cloning', async ({ page, request, browser }) => {
  const { headers, route, create } = await seed(page, request);
  const id = route.split('/').at(-1)!;
  const share = '/#share/' + id;
  const guest = await browser.newPage();
  const errors: string[] = [];
  guest.on('pageerror', (error) => errors.push(error.message));
  try {
    await guest.goto(share);
    await expect(guest.getByRole('button', { name: '重新加载' })).toBeVisible();
    expect((await request.post(route + '/share', { headers })).ok()).toBeTruthy();
    await guest.getByRole('button', { name: '重新加载' }).click();
    await expect(guest.getByRole('button', { name: '登录并克隆到我的空间' })).toBeVisible();
    const node = await create({ title: '共享文本', config: { prompt: '未修改' }, output: { text: '公开试读' } });
    await guest.reload();
    await expect(guest.locator('.react-flow__node[data-id="' + node.id + '"]')).toBeVisible();
    await page.goto('/?view=shared#share/' + id);
    const clone = page.waitForResponse((r) => r.url().endsWith(route + '/clone') && r.request().method() === 'POST');
    await page.getByRole('button', { name: '克隆到我的空间', exact: true }).click();
    const response = await clone;
    expect(response.ok()).toBeTruthy();
    const copy = await response.json();
    expect(copy.id).not.toBe(id);
    await expect(page).toHaveURL(new RegExp('#canvas/' + copy.id));
    expect((await request.delete(route + '/share', { headers })).ok()).toBeTruthy();
    await guest.reload();
    await expect(guest.getByRole('button', { name: '重新加载' })).toBeVisible();
    expect(errors).toEqual([]);
  } finally {
    await guest.close();
  }
});

test('leaving a share while cloning does not navigate back on a late response', async ({ page, request }) => {
  const { headers, route } = await seed(page, request);
  const id = route.split('/').at(-1)!;
  expect((await request.post(route + '/share', { headers })).ok()).toBeTruthy();
  await page.goto('/?view=shared#share/' + id);
  const clonePath = route + '/clone';
  let release!: () => void;
  const gate = new Promise<void>((done) => { release = done; });
  await page.route('**' + clonePath, async (pending) => {
    const response = await pending.fetch();
    await gate;
    await pending.fulfill({ response });
  });
  const started = page.waitForRequest((r) => r.url().endsWith(clonePath));
  await page.getByRole('button', { name: '克隆到我的空间', exact: true }).click();
  await started;
  const requestedCanvases: string[] = [];
  page.on('request', (r) => { if (r.method() === 'GET') requestedCanvases.push(r.url()); });
  const done = page.waitForResponse((r) => r.url().endsWith(clonePath));
  await page.getByTitle('返回首页').click();
  await expect(page.locator('form textarea').first()).toBeVisible();
  release();
  const copy = await (await done).json();
  // The home page keeps a stream open. Wait for the component to process the
  // response, and check for an attempted copy load as well as a route change.
  await page.evaluate(() => new Promise<void>((resolve) =>
    requestAnimationFrame(() => requestAnimationFrame(() => resolve()))));
  expect(requestedCanvases.some((url) => url.includes('/canvases/' + copy.id))).toBe(false);
  await expect(page).not.toHaveURL(new RegExp('#canvas/' + copy.id));
  await expect(page.locator('form textarea').first()).toBeVisible();
});

test('guest request is still editable after login, cancelling provider setup and hard reload', async ({ page, request }) => {
  const username = 'guest' + Date.now();
  const password = 'LocalFixtureOnly2026';
  expect((await request.post('/api/v1/auth/register', {
    data: { username, nickname: '续作', password },
  })).ok()).toBeTruthy();
  let runs = 0;
  page.on('request', (r) => { if (r.method() === 'POST' && r.url().endsWith('/runs')) runs++; });
  await page.goto('/');
  const draft = page.locator('form textarea').first();
  await draft.fill('只调整左边的配色，保留原图');
  await draft.press('Enter');
  await page.getByPlaceholder('输入用户名').fill(username);
  await page.getByPlaceholder('输入密码').fill(password);
  await page.getByRole('button', { name: '登录并继续创作', exact: true }).click();
  const settings = page.getByRole('dialog', { name: '设置' });
  await expect(settings).toBeVisible();
  await page.keyboard.press('Escape');
  await expect(settings).toBeHidden();
  await expect(draft).toHaveValue('只调整左边的配色，保留原图');
  await draft.fill('修订版，保留原图');
  await page.reload();
  await expect(draft).toHaveValue('修订版，保留原图');
  expect(runs).toBe(0);
});

test('conversation and spatial drafts survive closing and refreshing independently', async ({ page, request }) => {
  const { go, create, card, headers, route } = await seed(page, request);
  const versions = [{ id: 'station1', version: 1, text: '报站词' }, { id: 'station2', version: 2, text: '修订稿' }];
  const node = await create({
    title: '空间草稿', config: { prompt: '原稿' },
    output: { text: '报站词', active_version: 1, active_version_id: 'station1', versions },
  });
  await go();
  const input = page.getByPlaceholder(/继续描述，输入/);
  await input.fill('只优化一句');
  await page.reload();
  await expect(input).toHaveValue('只优化一句');
  const annotate = page.getByRole('button', { name: '圈画给 Agent' });
  await annotate.click();
  await expect(page.getByPlaceholder(/框选画面局部/)).toBeVisible();
  const bounds = await card(node.id).boundingBox();
  if (!bounds) throw new Error('缺少测试节点');
  await page.mouse.click(bounds.x + bounds.width / 2, bounds.y + bounds.height / 2);
  const note = page.getByPlaceholder(/补充该处修改要求|输入修改说明/);
  await note.fill('只改这处，不改背景');
  const confirm = page.getByRole('button', { name: '确认', exact: true });
  if (await confirm.isVisible()) await confirm.click();
  else await note.press('Enter');
  await page.getByPlaceholder(/补充整体修改说明/).fill('补充全局说明');
  await page.keyboard.press('Escape');
  await expect(page.getByPlaceholder(/补充整体修改说明/)).toBeHidden();
  await annotate.click();
  await expect(page.getByPlaceholder(/补充整体修改说明/)).toHaveValue('补充全局说明');
  await page.reload();
  await annotate.click();
  await expect(page.getByPlaceholder(/补充整体修改说明/)).toHaveValue('补充全局说明');
  const send = page.getByRole('button', { name: '发送给 Agent', exact: true });
  await expect(send).toBeEnabled();
  const renamed = await request.patch(route + '/nodes/' + node.id, {
    headers, data: {
      title: '新版空间草稿',
      output: { text: '修订稿', active_version: 2, active_version_id: 'station2', versions },
    },
  });
  expect(renamed.ok()).toBeTruthy();
  await page.reload();
  await expect(card(node.id)).toBeVisible();
  await annotate.click();
  await expect(send).toBeDisabled();
  const restore = page.getByRole('button', { name: '将画布节点切回 v1' });
  await expect(restore).toBeVisible();
  await restore.click();
  await expect(card(node.id)).toContainText('报站词');
  await expect(send).toBeDisabled(); // The title has still changed.
  await page.getByRole('button', { name: '核对后使用原位置的当前版本' }).click();
  await expect(send).toBeEnabled();
  await page.getByRole('button', { name: '清空全部标注' }).click();
  await expect(page.getByPlaceholder(/框选画面局部/)).toBeVisible();
});

test('share dialog identifies the canvas, team, and actual edit permission before moving', async ({ page, request }) => {
  const { go, headers, route } = await seed(page, request);
  const teams = await (await request.get('/api/v1/teams', { headers })).json();
  const team = teams.find((item: { is_default: boolean }) => item.is_default) ?? teams[0] ??
    await (await request.post('/api/v1/teams', { headers, data: { name: '空间测试' } })).json();
  await go();
  await page.getByTitle('分享与协作', { exact: true }).click();
  await page.getByRole('button', { name: '移至团队', exact: true }).click();
  const confirm = page.getByRole('dialog', { name: '转移至团队空间' });
  await expect(confirm).toContainText('「Review」');
  await expect(confirm).toContainText('「' + team.name + '」');
  await expect(confirm).toContainText('需申请并获批准');
  const moved = page.waitForResponse((r) => r.url().endsWith('/canvases/batch') && r.request().method() === 'POST');
  await confirm.getByRole('button', { name: '确认转移' }).click();
  const response = await moved;
  expect(response.ok()).toBeTruthy();
  const id = route.split('/').at(-1)!;
  expect(response.request().postDataJSON()).toMatchObject({ expected_titles: { [id]: 'Review' }, target_team_id: team.id });
  expect(await (await request.get(route, { headers })).json()).toMatchObject({ space_type: 'team', team_id: team.id });
});
