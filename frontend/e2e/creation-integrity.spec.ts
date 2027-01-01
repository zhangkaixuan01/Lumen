import { seed } from './seed';
import { execFileSync } from 'node:child_process';
import { test, expect, type Page, type APIRequestContext } from '@playwright/test';
test.beforeEach(async ({ baseURL }) => {
  if (!baseURL || !/^http:\/\/127\.0\.0\.1:\d+$/.test(baseURL) || process.env.APP_ENV !== 'test')
    throw Error('需要隔离测试环境');
});
test.use({ viewport: { width: 1440, height: 900 } });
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
    if (version === 1) {
      await page.getByRole('button', { name: '只看 v1' }).click();
      const dialog = page.getByRole('dialog').filter({ hasText: '只读预览 v1' });
      await expect(dialog).toContainText('first');
      await expect(dialog.getByText('另存 v1 为新节点')).toBeVisible();
      await page.keyboard.press('Escape');
      await expect(dialog).toBeHidden();
      await expect(target).toContainText('EditedText');
      await target.hover();
      await target.getByTitle(/切换历史版本/).click();
    }
    const button = page.getByRole('button', { name: '将 v' + version + ' 设为主版' });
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
  const drawer = Promise.withResolvers<void>();
  await page.route('**/MainChatDrawer-*.js*', async r => {
    await drawer.promise;
    await r.continue();
  }, { times: 1 });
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
  // The zoom controls are on the canvas but outside React Flow.
  const fit = page.getByRole('button', { name: '适应画布', exact: true });
  await fit.click();
  await fit.focus();
  await expect(fit).toBeFocused();
  drawer.resolve();
  const composer = page.locator('[data-reception-input]');
  await expect(composer).toBeVisible();
  await page.evaluate(() => new Promise<void>(resolve => {
    requestAnimationFrame(() => requestAnimationFrame(() => resolve()));
  }));
  await expect(fit).toBeFocused({ timeout: 2000 });
  await page.keyboard.press('ControlOrMeta+z');
  await expect.poll(async () => (await readNode()).output).toEqual({});
  await page.keyboard.press('ControlOrMeta+Shift+z');
  await expect.poll(async () => (await readNode()).output?.url).toBe(uploaded.url);
  await page.keyboard.press('ControlOrMeta+z');
  await expect.poll(async () => (await readNode()).output).toEqual({});
  await page.keyboard.press('/');
  await expect(composer).toBeFocused();
  const panel = page.getByRole('button', { name: 'Agent 面板', exact: true });
  await panel.click();
  await expect(panel).toHaveAttribute('aria-pressed', 'false');
  await panel.click();
  await expect(composer).toBeFocused();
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

test('a failed initial canvas load keeps editing closed and lets the user retry', async ({ page, request }) => {
  const { route } = await seed(page, request);
  const bootstrap = '**' + route + '/bootstrap*';
  await page.route(bootstrap, r => r.fulfill({ status: 503, json: { detail: 'temporary' } }));
  await page.goto('/?view=editor#canvas/' + route.split('/').at(-1));
  await expect(page.getByText('画布未能加载', { exact: true })).toBeVisible();
  await expect(page.getByRole('button', { name: '圈画给 Agent' })).toHaveCount(0);
  await page.unroute(bootstrap);
  await page.getByRole('button', { name: '重新加载' }).click();
  await expect(page.getByRole('main').getByRole('button', { name: 'Review', exact: true })).toBeVisible();
  await expect(page.getByRole('button', { name: '圈画给 Agent' })).toBeEnabled();
});

test('saving a text node confirms once without a duplicate Agent banner', async ({ page, request }) => {
  const { go, create, card } = await seed(page, request);
  const item = await create({ title: '旁白', output: { text: '傍晚的站台' } });
  await go();
  await card(item.id).click();
  const [saved] = await Promise.all([
    page.waitForResponse(response =>
      response.url().endsWith('/assets/from-node/' + item.id) && response.request().method() === 'POST'),
    page.getByRole('button', { name: '保存到素材库', exact: true }).click({ timeout: 6000 }),
  ]);
  expect(saved.ok()).toBeTruthy();
  await expect(page.getByRole('status').filter({ hasText: '已保存到素材库' })).toBeVisible();
  await expect(page.getByText(/^已保存到素材库/)).toHaveCount(1);
});

test('conversation and spatial drafts survive closing and refreshing independently', async ({ page, request }) => {
  const { go, create, card, headers, route } = await seed(page, request);
  const versions = [{ id: 'station1', version: 1, text: '报站词' }, { id: 'station2', version: 2, text: '修订稿' }];
  const node = await create({
    title: '空间草稿', config: { prompt: '原稿' },
    output: { text: '报站词', active_version: 1, active_version_id: 'station1', versions },
  });
  await go();
  const input = page.getByRole('textbox', { name: '给 Agent 的指令' });
  await input.fill('只优化一句');
  await page.reload();
  await expect(input).toHaveValue('只优化一句');
  const annotate = page.getByRole('button', { name: '圈画给 Agent' });
  await annotate.click();
  const overall = page.getByRole('textbox', { name: '整体修改说明', exact: true });
  await expect(overall).toBeVisible();
  await expect(overall).toHaveAttribute('placeholder', /框选/);
  const bounds = await card(node.id).boundingBox();
  if (!bounds) throw new Error('缺少测试节点');
  await page.mouse.click(bounds.x + bounds.width / 2, bounds.y + bounds.height / 2);
  const note = page.getByRole('textbox', { name: '局部修改说明', exact: true });
  await note.fill('只改这处，不改背景');
  const confirm = page.getByRole('button', { name: '确认', exact: true });
  if (await confirm.isVisible()) await confirm.click();
  else await note.press('Enter');
  await overall.fill('补充全局说明');
  await page.keyboard.press('Escape');
  await expect(overall).toBeHidden();
  await annotate.click();
  await expect(overall).toHaveValue('补充全局说明');
  // Hold the initial response so the first click cannot open a blank,
  // unbound editor and be lost when the real thread arrives.
  let release!: () => void;
  const gate = new Promise<void>(resolve => { release = resolve; });
  await page.route('**' + route + '/bootstrap*', async pending => {
    await gate;
    await pending.continue();
  }, { times: 1 });
  try {
    await page.reload();
    await expect(page.getByText('正在加载画布…', { exact: true })).toBeVisible();
    await expect(annotate).toHaveCount(0);
    await expect(input).toHaveCount(0);
  } finally {
    release();
  }
  await annotate.click();
  await expect(overall).toHaveValue('补充全局说明');
  const send = page.getByRole('button', { name: '发送给 Agent', exact: true });
  await expect(send).toBeEnabled();
  await send.click();
  const review = page.getByRole('dialog', { name: '确认交给 Agent 改图' });
  await expect(review).toContainText('只改这处，不改背景');
  await expect(review).toContainText('补充全局说明');
  await review.getByRole('button', { name: '取消' }).click();
  await expect(overall).toHaveValue('补充全局说明');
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
  await expect(overall).toBeVisible();
  await expect(overall).toHaveAttribute('placeholder', /框选/);
});

test('share dialog identifies the canvas, team, and actual edit permission before moving', async ({ page, request }) => {
  const { go, headers, route } = await seed(page, request);
  const teams = await (await request.get('/api/v1/teams', { headers })).json();
  const team = teams.find((item: { is_default: boolean }) => item.is_default) ?? teams[0] ??
    await (await request.post('/api/v1/teams', { headers, data: { name: '空间测试' } })).json();
  await go();
  await page.getByTitle('分享与协作', { exact: true }).click();
  await expect(page.getByRole('dialog', { name: '分享、克隆与团队协作' })).toContainText(team.name);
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

test('media review keeps a preview local until main-version confirmation', async ({ page, request }) => {
  const { go, create, card, route, headers } = await seed(page, request);
  const img = await page.screenshot();
  await page.route('**/sample-*.png', r => r.fulfill({ body: img, contentType: 'image/png' }));
  const versions = [1, 2].map(version => ({ id: 'img' + version, version, url: '/sample-' + version + '.png',
    width: 1440, height: 900, mime_type: 'image/png', prompt: '试稿' + version }));
  const item = await create({ node_type: 'image', title: '山林',
    output: { ...versions[1], active_version: 2, active_version_id: 'img2', versions } });
  const history = Promise.withResolvers<void>();
  await page.route('**/nodes/' + item.id + '/versions', async r => {
    await history.promise;
    await r.fulfill({ status: 503, json: { detail: '暂时无法读取历史' } });
  }, { times: 1 });
  await go();
  await card(item.id).click();
  const open = page.getByRole('button', { name: '全屏查看', exact: true });
  await open.click({ timeout: 5000 });
  const dialog = page.getByRole('dialog', { name: /全屏审片/ });
  const slider = dialog.getByRole('tab', { name: '滑块对比' });
  const sideBySide = dialog.getByRole('tab', { name: '并排对比' });
  try {
    await expect(slider).toBeDisabled();
    await expect(sideBySide).toBeDisabled();
    await expect(dialog.getByRole('status').filter({ hasText: '正在加载版本' })).toBeAttached();
    await expect(dialog.getByRole('tab', { name: '单画面' })).toHaveAttribute('aria-selected', 'true');
  } finally {
    history.resolve();
  }
  const retry = dialog.getByRole('button', { name: '重新加载版本' });
  await expect(retry).toBeVisible();
  await expect(slider).toBeDisabled();
  await retry.press('Enter');
  await expect(slider).toBeEnabled();
  await expect(sideBySide).toBeEnabled();
  await expect(retry).toHaveCount(0);
  await expect(dialog.getByRole('tab', { name: '单画面' })).toBeFocused();
  await slider.click();
  await expect(slider).toHaveAttribute('aria-selected', 'true');
  await dialog.getByTitle('左右互换对比版本').click();
  await expect(dialog.getByText('下载 v1', { exact: true })).toBeVisible();
  await expect(dialog.getByText('另存 v1 为新节点', { exact: true })).toBeVisible();
  await expect(dialog.getByTitle('点击复制提示词')).toHaveText('试稿1');
  await expect(dialog.getByText('打开工坊', { exact: true })).toHaveCount(0);
  await sideBySide.click();
  await expect(dialog.getByText('当前主版本')).toHaveCount(1);
  await dialog.getByText('单画面', { exact: true }).click();
  await expect(dialog.getByText('打开工坊', { exact: true })).toBeVisible();
  await dialog.getByText('预览 v1', { exact: true }).click({ timeout: 5000 });
  await expect(dialog.getByText('下载 v1', { exact: true })).toBeVisible();
  const review = page.getByRole('dialog', { name: /设为主版本/ });
  const activeVersion = async () => {
    const canvas = await (await request.get(route, { headers })).json();
    return canvas.nodes.find((n: { id: string }) => n.id === item.id).output.active_version;
  };
  await dialog.getByText('将 v1 设为主版').click();
  await expect(review).toContainText('画布出线 0 条');
  await review.getByRole('button', { name: '取消' }).click();
  await expect(dialog.getByText('主版 v2')).toBeVisible();
  expect(await activeVersion()).toBe(2);
  await dialog.getByText('将 v1 设为主版').click();
  await review.getByRole('button', { name: '设为主版本' }).click();
  await expect(dialog.getByText('主版 v1')).toBeVisible();
  await expect.poll(activeVersion).toBe(1);
  await page.reload();
  await card(item.id).click();
  await open.click();
  await expect(dialog.getByText('主版 v1')).toBeVisible();
});

test('media review provides unbound-name recovery without mistaking email for a reference', async ({ page, request }) => {
  const { go, create } = await seed(page, request);
  await create({ title: '车站', output: { text: '广播词' } });
  await go();
  const input = page.getByRole('textbox', { name: '给 Agent 的指令' });
  await input.fill('a+b@mail.com');
  await expect(page.getByText(/未绑定.*将按文字发送/)).toHaveCount(0);
  await input.fill('a+b@mail.com  润色 @mail.com');
  await expect(page.getByText(/@mail\.com 未绑定/).first()).toBeVisible();
  await page.getByRole('button', { name: '搜索绑定' }).click();
  await page.getByRole('button', { name: '车站', exact: true }).click({ timeout: 5000 });
  await expect(input).toHaveValue(/^a\+b@mail\.com  润色 @车站/);
  await expect(page.getByText(/@mail\.com 未绑定/)).toHaveCount(0);
  await expect(page.locator('summary').filter({ hasText: '引用 车站' }).first()).toBeVisible();
});

test('media review compares the bound source version and proofs a separate title locally', async ({ page, request }) => {
  const { go, create, card, headers, route } = await seed(page, request);
  const img = await page.screenshot();
  await page.route('**/proof-*.png', r => r.fulfill({ body: img, contentType: 'image/png' }));
  const versions = [1, 2].map(version => ({ id: 'src' + version, version, url: '/proof-' + version + '.png',
    width: 1440, height: 900, mime_type: 'image/png', prompt: '' }));
  const base = await create({ node_type: 'image', title: '母图', position_x: 640,
    output: { ...versions[1], active_version: 2, active_version_id: 'src2', versions } });
  await create({ title: '片名', position_x: 640, position_y: 530, output: { text: '等一班夜车' } });
  const output = { url: '/proof-result.png', width: 1440, height: 900, mime_type: 'image/png',
    image_revision: { id: base.id, version: 1, version_id: 'src1', protected_outside: true } };
  const result = await create({ node_type: 'image', title: '夜车', output });
  await go();
  await card(result.id).click();
  await page.getByRole('button', { name: '全屏查看', exact: true }).click();
  const dialog = page.getByRole('dialog', { name: /全屏审片/ });
  await dialog.getByRole('button', { name: '对照底图' }).click({ timeout: 8000 });
  await expect(dialog.getByAltText('编辑底图')).toHaveAttribute('src', '/proof-1.png');
  await expect(dialog.getByText('底图 v1', { exact: true })).toBeVisible();
  await dialog.getByRole('button', { name: '标题试排' }).click();
  await expect(dialog.getByAltText('编辑底图')).toHaveCount(0);
  const title = dialog.getByLabel('试排文字');
  await expect(title).toHaveText('等一班夜车');
  const first = (await title.boundingBox())!;
  await dialog.getByLabel('标题位置').selectOption('3');
  await dialog.getByLabel('标题字号').fill('10');
  await expect(title).toHaveCSS('text-align', 'right');
  expect((await title.boundingBox())!.y).toBeGreaterThan(first.y);
  await dialog.getByRole('button', { name: '隐藏试排' }).click();
  await expect(title).toHaveCount(0);
  const canvas = await (await request.get(route, { headers })).json();
  expect(canvas.nodes.find((n: { id: string }) => n.id === result.id).output).toMatchObject(output);
  expect(canvas.nodes.find((n: { id: string }) => n.id === base.id).output.active_version).toBe(2);
});

test('media review distinguishes the rendered revision from the draft after reload', async ({ page, request }) => {
  const { go, create, card } = await seed(page, request);
  const spec = { revision: 2, video_clips: [{ clip_id: 'cut1', node_id: 'source', out_sec: 3 }] };
  const item = await create({ node_type: 'video', title: '切点', config: { timeline_spec: spec },
    output: { active_version: 1, url: '/preview.mp4', versions: [{ version: 1, url: '/preview.mp4',
      timeline_spec: { ...spec, revision: 1 } }] } });
  await go();
  await expect(card(item.id)).toContainText('预览 r1 · 草稿 r2');
  await page.reload();
  await expect(card(item.id)).toContainText('预览 r1 · 草稿 r2');
  await card(item.id).click();
  await page.getByRole('button', { name: '全屏播放', exact: true }).click({ timeout: 5000 });
  await expect(page.getByRole('dialog', { name: /全屏审片/ })).toContainText('预览 r1 · 草稿 r2');
});

test('media review allows a same-source choice before loading the timeline', async ({ page, request }) => {
  const { go, create } = await seed(page, request);
  const base = await create({ title: '母片', node_type: 'video', output: { url: '/base.mp4', duration: 4.5 } });
  await create({ title: '修剪版', node_type: 'video', position_x: 720, output: {
    url: '/trim.mp4', duration: 4.08, operation: '视频修剪', origin_node_id: base.id } });
  await go();
  await page.getByTitle(/分镜剪辑台 · 多轨/).click({ timeout: 5000 });
  await expect(page.getByText('确认入剪镜头')).toBeVisible();
  await expect(page.getByText('使用 1 段')).toBeVisible();
  await page.getByRole('checkbox', { name: /母片/ }).check();
  await page.getByText('使用 2 段').click();
  await expect(page.getByText('确认入剪镜头')).toHaveCount(0);
  await expect(page.getByText('交付记录', { exact: false }).first()).toBeVisible();
});

test('media review opens a printable sheet and downloads a document in the same page', async ({ page, request }) => {
  const { go, create } = await seed(page, request);
  const img = await page.screenshot();
  await page.route('**/sample.png', r => r.fulfill({ body: img, contentType: 'image/png' }));
  await create({ node_type: 'image', title: '分镜一', output: { url: '/sample.png', width: 1440, height: 900 } });
  await go();
  await page.getByTitle(/分镜剪辑台 · 多轨/).click({ timeout: 5000 });
  await page.getByRole('button', { name: '分镜脚本 PDF' }).click({ timeout: 5000 });
  await expect(page.frameLocator('iframe[title="分镜脚本打印页"]').locator('body')).toContainText('分镜一');
  const download = page.waitForEvent('download');
  await page.getByRole('button', { name: '下载文稿' }).click();
  expect((await download).suggestedFilename()).toMatch(/\.md$/);
  await page.getByText('返回工程', { exact: true }).click();
  await expect(page.getByRole('dialog', { name: /Timeline Studio/ })).toBeVisible();
});

test('media review restores purpose text and speaker across sound effect and music edits', async ({ page, request }) => {
  const { go, create, card } = await seed(page, request);
  const a = await create({ node_type: 'audio', title: '语音稿', status: 'idle',
    config: { model: 'volcengine:doubao-seed-audio-1-5-261128', prompt: '一段对白',
      params: { purpose: 'voice', voice_id: 'zh_female_warm', speed_ratio: 1.2 } } });
  await go();
  await card(a.id).click();
  const switchTask = async (label: string) => {
    await page.getByTitle('切换音频任务类型').click({ timeout: 5000 });
    const saved = page.waitForRequest(r => r.method() === 'PATCH' && r.url().endsWith('/nodes/' + a.id) &&
      r.postDataJSON().config?.params?.purpose, { timeout: 5000 });
    await page.getByRole('button', { name: new RegExp('^' + label + '\\s') }).first().click({ timeout: 5000 });
    return (await saved).postDataJSON().config;
  };
  const fx = await switchTask('音效');
  expect(fx.prompt).toBe('');
  expect(fx.params.voice_id).toBeUndefined();
  expect((await switchTask('音乐')).prompt).toBe('');
  const voice = await switchTask('语音');
  expect(voice.prompt).toBe('一段对白');
  expect(voice.params).toMatchObject({ purpose: 'voice', voice_id: 'zh_female_warm', speed_ratio: 1.2 });
});

test('media review selects a named frame and returns to the video with the manual ratio intact', async ({ page, request }) => {
  page.setDefaultTimeout(8000);
  const { go, create, card } = await seed(page, request);
  const img = await page.screenshot();
  await page.route('**/frame.png', r => r.fulfill({ body: img, contentType: 'image/png' }));
  await create({ node_type: 'image', title: '候选风景', position_x: 800,
    output: { url: '/frame.png', width: 1920, height: 1080, active_version: 2,
      versions: [{ version: 2, url: '/frame.png', width: 1920, height: 1080 }] } });
  const target = await create({ node_type: 'video', title: '首帧测试', status: 'idle',
    config: { model: 'volcengine:doubao-seedance-2-5-260628', params: { video_mode: 'first_last', ratio: '9:16' } } });
  await go();
  const video = card(target.id);
  await video.click();
  // The composer follows the video, so pan the first-frame controls clear of the sidebar.
  const stage = (await page.locator('.react-flow').boundingBox())!;
  await page.mouse.move(stage.x + stage.width / 2, stage.y + 110);
  await page.mouse.wheel(-280, 90);
  await expect(page.locator('[data-node-composer]')).toBeInViewport({ ratio: 0.99 });
  const before = await video.boundingBox();
  await page.getByTitle('从画布选择图片作为首帧').click({ timeout: 5000 });
  await page.getByLabel('搜索首尾帧图片').fill('风景');
  await page.getByRole('button', { name: '候选风景 · v2', exact: true }).click();
  await page.getByRole('button', { name: '定位', exact: true }).click();
  await expect.poll(async () => Math.abs((await video.boundingBox())!.x - before!.x)).toBeGreaterThan(100);
  await page.getByRole('button', { name: '完成 (1)' }).click();
  await expect(page.getByText(/手选 9:16.*首帧 16:9.*可能裁切/)).toBeVisible();
  await expect.poll(async () => Math.abs((await video.boundingBox())!.x - before!.x)).toBeLessThan(3);
  const remove = page.getByTitle('移除首帧');
  await expect(remove).toBeInViewport({ ratio: 0.99 });
  await remove.click();
  await expect(page.getByText(/手选 9:16.*绑定后/)).toBeVisible();
});

test('media review passes only the selected shot into a saved edit and removes the target without changing free text', async ({ page, request }) => {
  const { go, create, card } = await seed(page, request);
  const img = await page.screenshot();
  await page.route('**/test-shot-*.png', r => r.fulfill({ body: img, contentType: 'image/png' }));
  const make = (position: number, title: string) => create({ node_type: 'image', title, position_x: position,
    output: { url: '/test-shot-' + position + '.png', width: 1440, height: 900 } });
  const selected = await make(50, '第一镜');
  await make(610, '未选择的风景');
  await go();
  await card(selected.id).click();
  await page.getByTitle(/分镜剪辑台 · 多轨/).click();
  await expect(page.getByText('入剪清单 · 1 段')).toBeVisible();
  await page.getByRole('button', { name: 'AI 协助精剪' }).click();
  const target = page.locator('summary').filter({ hasText: '精剪目标' }).first();
  await expect(target).toContainText('播放头');
  await expect(target).not.toContainText('选区提示');
  const input = page.getByRole('textbox', { name: '给 Agent 的指令' });
  await input.fill('缩短到两秒');
  await page.reload();
  await expect(target).toContainText('播放头');
  await page.getByRole('button', { name: /^移除参考 / }).first().click({ timeout: 5000 });
  await expect(input).toHaveValue('缩短到两秒');
  await expect(target).toHaveCount(0);
});

test('media review shows binding and literal choices while typing in the bottom composer', async ({ page, request }) => {
  const { go } = await seed(page, request);
  await go();
  const panel = page.getByRole('button', { name: 'Agent 面板', exact: true });
  await expect(panel).toHaveAttribute('aria-pressed', 'true');
  await panel.click();
  await expect(panel).toHaveAttribute('aria-pressed', 'false');
  const expand = page.getByRole('button', { name: '展开 Agent 输入框' });
  await expect(expand).toHaveText('告诉 Agent 下一步怎么改');
  await expand.press('Enter');
  const input = page.locator('textarea:not([data-reception-input]):visible').first();
  const bar = input.locator('..');
  await input.fill('场景 @月台');
  await expect(bar.getByText(/@月台 未绑定/)).toBeVisible();
  await bar.getByRole('button', { name: '保留原文' }).click();
  await expect(input).toHaveValue('场景 @月台');
  await bar.getByRole('button', { name: /重新绑定/ }).click();
  await bar.getByRole('button', { name: '新建文本节点' }).click();
  await expect(bar.locator('summary').filter({ hasText: '引用 月台' })).toBeVisible();
  await expect(page.locator('.react-flow__node')).toHaveCount(1);
});

test('media review can undo an upload after the server saves but before its reply', async ({ page, request }) => {
  const { go, create, card, route, headers } = await seed(page, request);
  const { id } = await create({ node_type: 'image', status: 'idle', title: '导入时序' });
  await go();
  const target = card(id);
  const file = { name: 'delayed.png', mimeType: 'image/png', buffer: await target.screenshot() };
  let release!: () => void, saved!: () => void;
  const gate = new Promise<void>(done => { release = done; });
  const committed = new Promise<void>(done => { saved = done; });
  await page.route('**/nodes/' + id, async r => {
    const request = r.request();
    if (request.method() !== 'PATCH' || !request.postDataJSON().output?.url) return r.continue();
    const reply = await r.fetch();
    saved();
    await gate;
    await r.fulfill({ response: reply });
  });
  try {
    await target.locator('input[type="file"]').setInputFiles(file);
    await committed;
    const fit = page.getByRole('button', { name: '适应画布', exact: true });
    await fit.focus();
    await fit.press('ControlOrMeta+z');
  } finally { release(); }
  await expect.poll(async () => (await (await request.get(route, { headers })).json()).nodes[0].output).toEqual({});
});

test('media review batches library files into free space and restores layout after reload', async ({ page, request }) => {
  const { go, headers, route, create } = await seed(page, request);
  const prior = await create({ title: '保留位置', config: { locked: true }, output: { text: '固定' } });
  const files = new Map<string, [number, number]>();
  for (const [width, height] of [[640, 360], [320, 568], [128, 502], [960, 125]]) {
    const buffer = await page.screenshot({ type: 'jpeg', clip: { x: 0, y: 0, width, height } });
    const upload = await request.post('/api/v1/assets/upload', { headers,
      multipart: { file: { name: 'card-' + width + '.jpg', mimeType: 'image/jpeg', buffer } } });
    expect(upload.ok()).toBeTruthy();
    files.set((await upload.json()).id, [width, height]);
  }
  await go();
  await page.getByRole('button', { name: '素材库 L', exact: true }).click();
  await expect(page.getByText(/上传文件.*640×360/).first()).toBeVisible({ timeout: 6000 });
  await expect(page.getByRole('button', { name: /^插入画布 · / })).toHaveCount(4);
  const wide = page.getByRole('button', { name: /^插入画布 · .*640/ });
  await expect(wide).toHaveAccessibleDescription(/上传文件.*640×360/);
  await expect(wide).toHaveAttribute('title', /插入画布.*640×360/);
  await page.getByRole('button', { name: '选择多项', exact: true }).click();
  const select = page.getByRole('button', { name: /^选择素材 · / }).first();
  await select.press('Space');
  await expect(select).toHaveAttribute('aria-pressed', 'true');
  await page.getByRole('button', { name: '全选', exact: true }).click();
  await page.getByRole('button', { name: '插入画布', exact: true }).click();
  const readNodes = async () => (await (await request.get(route, { headers })).json()).nodes;
  await expect.poll(async () => (await readNodes()).length).toBe(5);
  await page.reload();
  await expect(page.locator('.react-flow__node')).toHaveCount(5);
  const nodes = await readNodes();
  const boxes = [];
  for (const node of nodes) {
    if (node.id === prior.id) {
      expect([node.position_x, node.position_y]).toEqual([120, 120]);
    } else {
      expect([node.output.width, node.output.height]).toEqual(files.get(node.output.asset_id));
      expect(node.output.versions[0].width).toBe(node.output.width);
    }
    const { position_x: x, position_y: y, width: w, height: h } = node;
    for (const box of boxes) {
      expect(x + w <= box.x || box.x + box.w <= x || y + h <= box.y || box.y + box.h <= y).toBe(true);
    }
    boxes.push({ x, y, w, h });
  }
});

test('media review keeps newer edits in the timeline while a handoff save is in flight', async ({ page, request }) => {
  const { go, create } = await seed(page, request);
  const img = await page.screenshot();
  await page.route('**/late-shot.png', r => r.fulfill({ body: img, contentType: 'image/png' }));
  await create({ node_type: 'image', title: '傍晚',
    output: { url: '/late-shot.png', width: 1440, height: 900 } });
  await go();
  await page.getByTitle(/分镜剪辑台 · 多轨/).click();
  const saved = Promise.withResolvers<void>();
  const release = Promise.withResolvers<void>();
  await page.route('**/timeline-draft', async route => {
    const response = await route.fetch();
    saved.resolve();
    await release.promise;
    await route.fulfill({ response });
  }, { times: 1 });
  const assist = page.getByRole('button', { name: 'AI 协助精剪' });
  const title = page.getByPlaceholder(/成片工程/);
  try {
    await assist.click();
    await saved.promise;
    await title.fill('黄昏回望');
  } finally {
    release.resolve();
  }
  await expect(page.getByText(/保存期间有新修改/)).toBeVisible({ timeout: 4000 });
  await expect(title).toHaveValue('黄昏回望');
  await assist.click();
  const target = page.locator('summary').filter({ hasText: '精剪目标' }).first();
  await expect(target).toContainText('黄昏回望');
  await expect(target).toContainText('时间轴工程 · 1 段');
  const input = page.getByRole('textbox', { name: '给 Agent 的指令' });
  await input.fill('保留 @黄昏回望  这几个字');
  await page.getByRole('button', { name: /^移除参考 / }).first().click();
  await expect(input).toHaveValue('保留 @黄昏回望  这几个字');
  await expect(target).toHaveCount(0);
});

test('media review keeps a cancelled sound request and replaces only a confirmed fine edit', async ({ page, request }) => {
  const { go, create } = await seed(page, request);
  const img = await page.screenshot();
  await page.route('**/rain-shot.png', r => r.fulfill({ body: img, contentType: 'image/png' }));
  await create({ node_type: 'image', title: '雨夜',
    output: { url: '/rain-shot.png', width: 1440, height: 900 } });
  await go();
  const timeline = page.getByTitle(/分镜剪辑台 · 多轨/);
  await timeline.click();
  await page.getByRole('button', { name: 'AI 协助精剪' }).click();
  const target = page.locator('summary').filter({ hasText: '精剪目标' }).first();
  await expect(target).toContainText('时间轴工程');
  const input = page.getByRole('textbox', { name: '给 Agent 的指令' });
  await input.fill('延长最后一镜');
  await timeline.click();
  await page.getByTitle('内置音效', { exact: true }).click();
  await page.getByRole('button', { name: 'AI 生成音效', exact: true }).click();
  const sound = page.getByPlaceholder(/描述想要的真实拟音/);
  await sound.fill('屋檐滴水');
  const handoff = page.getByRole('button', { name: '交给 Agent', exact: true });
  page.once('dialog', d => d.dismiss());
  await handoff.click();
  await expect(sound).toHaveValue('屋檐滴水');
  await expect(input).toHaveValue('延长最后一镜');
  page.once('dialog', d => d.accept());
  await handoff.click();
  await expect(input).toHaveValue(/音效节点.*屋檐滴水/);
  await expect(target).toHaveCount(0);
});

test.describe('phase C', () => {
  test.beforeEach(({ page }) => {
    page.setDefaultTimeout(6000);
  });

  test('choosing an example never moves the cursor after the user selects its text', async ({ page, request }) => {
    await seed(page, request);
    await page.goto('/?home');
    const chip = page.getByRole('button', { name: '视频', exact: true }).first();
    await expect(chip).toBeVisible();
    // Enter select-all in the same frame as React commits the example. A delayed
    // caret reset would silently append the user's next prompt to the example.
    const selection = await chip.evaluate(async button => {
      (button as HTMLButtonElement).click();
      await Promise.resolve();
      const input = document.querySelector('form textarea') as HTMLTextAreaElement;
      input.focus();
      input.select();
      await new Promise(resolve => requestAnimationFrame(resolve));
      return { text: input.value, start: input.selectionStart, end: input.selectionEnd };
    });
    expect(selection.text).toContain('车站');
    expect([selection.start, selection.end]).toEqual([0, selection.text.length]);
    await page.keyboard.insertText('纯文本草稿');
    await expect(page.locator('form textarea').first()).toHaveValue('纯文本草稿');
  });

  test('home preserves a draft across setup and imports without a model', async ({ page, request }) => {
    await seed(page, request);
    const submissions: string[] = [];
    page.on('request', (r) => {
      if (r.method() === 'POST' && /\/(?:runs|chat|generate)(?:\/|$)/.test(r.url()))
        submissions.push(r.url());
    });
    await page.goto('/?home');
    const draft = page.locator('form textarea').first();
    for (const name of ['图像', '音频', '视频']) {
      await page.getByRole('button', { name, exact: true }).first().click();
      await expect(draft).toHaveValue(/车站/);
    }
    await draft.fill('纯文本草稿');
    await draft.press('Enter');
    const setup = page.getByRole('dialog', { name: '设置' });
    await setup.getByRole('button', { name: '稍后配置，返回创作' }).click();
    await expect(draft).toHaveValue('纯文本草稿');
    await draft.fill('');
    await page
      .locator('input[type="file"]')
      .first()
      .setInputFiles({
        name: 'station.png',
        mimeType: 'image/png',
        buffer: await page.screenshot(),
      });
    await page.getByRole('button', { name: '仅导入画布' }).click();
    await expect(page.locator('.react-flow__node')).toHaveCount(1);
    await expect(setup).toBeHidden();
    await page.reload();
    await expect(page.locator('.react-flow__node')).toHaveCount(1);
    expect(submissions).toEqual([]);
  });

  test('a configured Agent gets the saved home reference once and uses the selected provider', async ({ page, request }) => {
    await seed(page, request);
    await page.route('**/settings/providers', route =>
      route.fulfill({ json: { fields: {}, deepseek_enabled: true, ark_enabled: false } }));
    const runs: Record<string, unknown>[] = [];
    await page.route('**/canvases/*/runs', route => {
      if (route.request().method() !== 'POST') return route.continue();
      runs.push(route.request().postDataJSON());
      return route.fulfill({ json: { run_id: 'home-run', status: 'queued' } });
    });
    const ready = page.waitForResponse('**/settings/providers');
    await page.goto('/?home');
    await ready;
    const draft = page.locator('form textarea').first();
    await draft.fill('根据参考图说明光线');
    await page.locator('input[type="file"]').first().setInputFiles({
      name: 'light.png', mimeType: 'image/png', buffer: await page.screenshot(),
    });
    await expect(page.getByRole('button', { name: '仅导入画布' })).toBeEnabled();
    await draft.press('Enter');
    await expect.poll(() => runs.length).toBe(1);
    const node = page.locator('.react-flow__node');
    await expect(node).toHaveCount(1);
    expect(runs).toEqual([expect.objectContaining({
      message: '根据参考图说明光线',
      model: expect.stringMatching(/^deepseek:/),
      selected_node_ids: [await node.getAttribute('data-id')],
    })]);
    expect(runs[0]).not.toHaveProperty('focused_node_ids');
  });

  test('a rejected node save keeps the import draft and cannot submit partial references', async ({ page, request }) => {
    await seed(page, request);
    let runs = 0;
    page.on('request', r => {
      if (r.method() === 'POST' && r.url().endsWith('/runs')) runs++;
    });
    await page.route('**/canvases/*/nodes', route => route.request().method() === 'POST'
      ? route.fulfill({ status: 409, json: { detail: '保存冲突' } })
      : route.continue());
    await page.goto('/?home');
    await page.locator('input[type="file"]').first().setInputFiles({
      name: 'reference-c.png', mimeType: 'image/png', buffer: await page.screenshot(),
    });
    await page.getByRole('button', { name: '仅导入画布' }).click();
    await expect(page.getByText(/已保留首页草稿/).first()).toBeVisible();
    await page.goBack();
    await expect(page.getByRole('button', { name: '仅导入画布' })).toBeEnabled();
    expect(runs).toBe(0);
  });

  test('a delayed provider read cannot start a run with optimistic defaults', async ({ page, request }) => {
    await seed(page, request);
    const actions: string[] = [];
    let release!: () => void;
    const gate = new Promise<void>((resolve) => { release = resolve; });
    await page.route('**/settings/providers', async route => {
      await gate;
      await route.continue();
    });
    page.on('request', r => {
      if (r.method() === 'POST' && /\/(canvases|runs)$/.test(r.url())) actions.push(r.url());
    });
    const reading = page.waitForRequest('**/settings/providers');
    await page.goto('/?home');
    await reading;
    const draft = page.locator('form textarea').first();
    const settings = page.getByRole('dialog', { name: '设置' });
    try {
      await draft.fill('先写一段旁白');
      await draft.press('Enter');
      await expect(settings).toBeVisible({ timeout: 4000 });
    } finally {
      release();
    }
    await settings.getByRole('button', { name: '稍后配置，返回创作' }).click();
    await expect(draft).toHaveValue('先写一段旁白');
    expect(actions).toEqual([]);
  });

  test('Agent and canvas remain reachable across widths and preserve a slash draft', async ({
    page,
    request,
  }) => {
    const { go } = await seed(page, request);
    await go();
    const panel = page.getByRole('button', { name: 'Agent 面板', exact: true });
    const input = page.locator('textarea[data-reception-input]');
    for (const width of [390, 600, 1024, 1440]) {
      await page.setViewportSize({ width, height: 760 });
      await expect(panel).toBeInViewport();
      const title = page.getByRole('main').getByRole('button', { name: 'Review', exact: true });
      const rail = page.locator('[data-creation-rail]');
      const tools = rail.locator('button');
      for (const element of [title, tools.first(), tools.last()]) {
        await expect(element).toBeInViewport({ ratio: 0.99 });
        await expect
          .poll(() =>
            element.evaluate((el) => {
              const bounds = el.getBoundingClientRect();
              return [0.15, 0.5, 0.85].every((p) =>
                el.contains(
                  document.elementFromPoint(bounds.x + bounds.width * p, bounds.y + bounds.height / 2),
                ),
              );
            }),
          )
          .toBeTruthy();
      }
      await expect(input).toBeInViewport();
      const collapse = page.getByRole('button', { name: /收起 Agent ·/ });
      if (width < 720) {
        await input.fill('/voice');
        await expect(page.getByText('配音与旁白', { exact: true })).toBeInViewport();
        await input.press('Enter');
        await expect(input).toHaveValue(/配音/);
        await input.fill('保留草稿');
        await collapse.click();
        await expect(panel).toHaveAttribute('aria-pressed', 'false');
        await panel.click();
      } else {
        await expect(collapse).toBeHidden();
      }
      await expect(input).toHaveValue('保留草稿');
      expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width);
    }
  });

  test('slash menu keeps the active command in view above a phone keyboard', async ({ page, request }) => {
    const { go } = await seed(page, request);
    await page.setViewportSize({ width: 390, height: 780 });
    await go();
    const input = page.locator('textarea[data-reception-input]');
    await input.fill('/');
    await page.setViewportSize({ width: 390, height: 359 });
    const menu = page.getByRole('listbox', { name: '导演快捷指令菜单' });
    await expect(menu.getByText('发给 Agent 会调用模型')).toHaveCount(1);
    const local = menu.getByRole('option', { name: /音频修剪/ });
    await expect(local).toContainText('本地工具');
    await expect(local).not.toHaveAttribute('aria-describedby');
    const active = page.getByRole('option', { selected: true });
    await expect(active).toHaveAccessibleDescription('发给 Agent 会调用模型');
    await input.fill('/trim');
    await expect(local).toHaveCount(1);
    await expect(menu.getByText('发给 Agent 会调用模型')).toHaveCount(0);
    await input.fill('/');
    for (const key of ['Home', 'ArrowUp', 'ArrowDown']) {
      await input.press(key);
      await expect.poll(() => active.evaluate(el => {
        const box = el.getBoundingClientRect();
        return [box.top + 4, box.bottom - 4].every(y =>
          el.contains(document.elementFromPoint(box.x + box.width / 2, y)));
      })).toBeTruthy();
    }
    await input.press('Enter');
    await expect(input).toHaveValue(/配音/);
    await expect(input).toBeFocused();
  });

  test('caption search, scoped links and audio quick creation', async ({ page, request }) => {
    const { go, create } = await seed(page, request);
    const { id } = await create({
      title: '车站',
      node_type: 'video',
      output: { subtitle_srt: '1\n00:00:03,000 --> 00:00:05,000\n远处的钟声' },
    });
    await go();
    const more = page.getByRole('button', { name: '更多画布操作' });
    if (await more.isVisible()) await more.click();
    await page
      .getByTitle(/搜索节点/)
      .first()
      .click();
    const search = page.getByPlaceholder('搜索节点标题、提示词或文本内容...');
    await search.fill('钟声');
    const only = page.getByText('只搜标题');
    await only.click();
    await expect(page.getByText('未找到匹配的节点')).toBeVisible();
    await only.click();
    await expect(page.getByText(/远处的钟声/).first()).toBeVisible();
    await search.press('Enter');
    await expect(page.locator('.react-flow__node.selected')).toHaveAttribute('data-id', id);
    if (await more.isVisible()) await more.click();
    await page.getByTitle('分享与协作').first().click();
    await page.getByText('已有权限的人', { exact: true }).click();
    await page.getByText('选中结果', { exact: true }).click();
    await expect(page.getByText(/不授予新权限/)).toBeVisible();
    await expect(page.getByRole('button', { name: '复制分享链接' })).toBeEnabled();
    await page.keyboard.press('Escape');
    await expect(page.getByRole('dialog')).toHaveCount(0);
    const fit = page.getByRole('button', { name: '适应画布', exact: true });
    await fit.focus();
    await fit.dispatchEvent('keydown', { key: 's', isComposing: true, bubbles: true });
    await expect(page.locator('.react-flow__node')).toHaveCount(1);
    await fit.press('s');
    await expect(page.locator('.react-flow__node')).toHaveCount(2);
  });

  test('internal links locate live nodes and report missing targets', async ({
    page, request,
  }) => {
    const { go, create, card, route } = await seed(page, request);
    const { id } = await create({ title: '定位目标', output: { text: '月台' } });
    await go();
    const path = '#canvas/' + route.split('/').pop() + '?node=';
    await page.goto(path + id);
    await expect(card(id)).toHaveClass(/selected/);
    await page.goto(path + 'gone');
    await expect(page.getByText(/链接中的节点或对话已不可用/)).toBeVisible();
  });

  test('Tab keeps a pin local and cancelling dispatch only publishes the review', async ({
    page,
    request,
  }) => {
    const { go, route, headers } = await seed(page, request);
    await go();
    // The initial Agent input can already own keyboard focus.
    await page.getByRole('button', { name: '适应画布', exact: true }).press('c');
    await page.locator('.react-flow__pane').click({ position: { x: 260, y: 210 } });
    const pin = page.getByPlaceholder(/给团队评论/);
    await expect(pin).toHaveAttribute('maxlength', '500');
    await pin.fill('请保留晨雾');
    await pin.dispatchEvent('keydown', { key: 'Enter', isComposing: true, bubbles: true });
    await pin.press('Tab');
    await expect(pin).toHaveValue('请保留晨雾');
    await page.getByRole('button', { name: '发布后确认交给 Agent' }).click();
    await expect(page.getByText(/Agent 对话可能产生费用/)).toBeVisible();
    await page.getByRole('button', { name: '取消', exact: true }).last().click();
    const canvas = await (await request.get(route, { headers })).json();
    expect(canvas.settings.comments.map((c: { text: string }) => c.text)).toEqual(['请保留晨雾']);
    await expect(page.getByRole('dialog', { name: '设置' })).toBeHidden();
    await expect(page.getByRole('button', { name: /审片批注 · 1 条待处理/ })).toHaveCount(1);
  });
});

test('phase C · project location survives refresh and narrow tools fit a long name', async ({
  page,
  request,
}) => {
  const { headers } = await seed(page, request);
  const name = '列车到站'.repeat(12);
  const { id } = await (
    await request.post('/api/v1/folders', { headers, data: { name, space_type: 'personal' } })
  ).json();
  const res = await request.post('/api/v1/canvases', {
    headers,
    data: { title: 'Story', folder_id: id },
  });
  expect(res.ok()).toBeTruthy();
  await page.goto('/?start#workspace');
  await page.locator('main').getByText(name, { exact: true }).first().click();
  await expect(page.getByText('Story', { exact: true }).first()).toBeVisible();
  await page.reload();
  await expect(page.getByText('Story', { exact: true }).first()).toBeVisible();
  const add = page.getByRole('button', { name: '新建画布', exact: true }).first();
  for (const width of [390, 600, 1024]) {
    await page.setViewportSize({ width, height: 780 });
    await expect(add).toBeEnabled();
    await expect
      .poll(() =>
        add.evaluate((el) => {
          const r = el.getBoundingClientRect();
          return (
            r.x >= 0 &&
            r.right <= innerWidth &&
            r.bottom <= innerHeight &&
            el.contains(document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2))
          );
        }),
      )
      .toBeTruthy();
    await add.focus();
    await expect(add).toBeFocused();
  }
});

test('phase C · member receives new work on focus, can comment but cannot generate, and loses access on removal', async ({
  page,
  request,
}) => {
  const { me, newUser } = await seed(page, request);
  const owner = await newUser('Beta');
  const headers = { Authorization: 'Bearer ' + owner.access_token };
  const name = '小站美术组';
  const team = await (await request.post('/api/v1/teams', { headers, data: { name } })).json();
  const members = '/api/v1/teams/' + team.id + '/members';
  const added = await request.post(members, { headers, data: { identifier: me.user.username } });
  expect(added.ok()).toBeTruthy();
  await page.goto('/?start#workspace');
  await page
    .getByRole('button', { name: new RegExp(name + '$') })
    .first()
    .click();
  await page.reload();
  await expect(page.locator('main').getByText(name, { exact: true }).first()).toBeVisible();
  const canvas = await request.post('/api/v1/canvases', {
    headers,
    data: { title: '新到站', space_type: 'team', team_id: team.id },
  });
  expect(canvas.ok()).toBeTruthy();
  const { id } = await canvas.json();
  await page.evaluate(() => window.dispatchEvent(new Event('focus')));
  const work = page.locator('main').getByText('新到站', { exact: true }).first();
  await expect(work).toBeVisible();
  await page.goto('/?review#canvas/' + id);
  const apply = page.getByRole('button', { name: '申请编辑权限', exact: true }).first();
  const review = page.getByRole('button', { name: '查看与批注' });
  for (const width of [320, 390, 768, 1440]) {
    await page.setViewportSize({ width, height: 780 });
    for (const target of [review, apply]) {
      await expect.poll(() => target.evaluate(el => {
        const box = el.getBoundingClientRect();
        return [box.x + 2, box.right - 2].every(x =>
          el.contains(document.elementFromPoint(x, box.y + box.height / 2)));
      })).toBeTruthy();
    }
  }
  await apply.click();
  await page.getByRole('button', { name: '发送申请' }).click();
  await expect(page.getByText(/编辑权限审批中/).first()).toBeVisible();
  await review.click();
  const drawer = page.getByLabel('审片批注抽屉');
  const note = drawer.getByPlaceholder(/只读审阅模式/);
  await note.fill('再晚一点开灯');
  await note.press('Enter');
  await expect(drawer.getByText('再晚一点开灯')).toBeVisible();
  await drawer.getByRole('button', { name: /回复/ }).first().click();
  const reply = drawer.getByPlaceholder(/回复讨论/);
  await expect(reply).toHaveAttribute('maxlength', '400');
  await reply.fill('晚一秒即可');
  await reply.press('Enter');
  await expect(drawer.getByText('晚一秒即可')).toBeVisible();
  await expect(drawer.getByRole('button', { name: /交给 Agent/ })).toHaveCount(0);
  await page.goto('/?return#workspace');
  await expect(work).toBeVisible();
  const removed = await request.delete(members + '/' + me.user.id, { headers });
  expect(removed.ok()).toBeTruthy();
  await page.evaluate(() => window.dispatchEvent(new Event('focus')));
  await expect(work).toHaveCount(0);
  await expect(page.locator('main').getByText('Review', { exact: true }).first()).toBeVisible();
});

test('phase C · translated settings, sharing and audit respect user titles', async ({
  page,
  request,
}) => {
  const { go, create } = await seed(page, request);
  await create({ title: '初稿', output: { text: '车站' } });
  await page.evaluate(() => localStorage.setItem('lumen_locale', 'en'));
  await go();
  await expect(page.getByText('初稿', { exact: true }).first()).toBeVisible();
  await page
    .getByTitle(/分享与协作|Share and collaborate/)
    .first()
    .click();
  const dialog = page.getByRole('dialog', { name: 'Share, clone and collaborate' });
  await expect(dialog.getByRole('button', { name: 'Copy link' })).toBeDisabled();
  await expect(dialog.getByText(/Signed-in visitors can clone/)).toHaveCount(1);
  await expect(dialog.getByText(/Enable public sharing to copy/)).toHaveCount(0);
  await page.keyboard.press('Escape');
  await expect(dialog).toHaveCount(0);
  await page.getByRole('button', { name: 'Alpha', exact: true }).click();
  await page.getByRole('button', { name: 'Settings', exact: true }).first().click();
  await expect(
    page.getByRole('dialog', { name: 'Settings' }).getByPlaceholder('Your display name'),
  ).toHaveValue('Alpha');
  await page.evaluate(() => localStorage.setItem('lumen_locale', 'zh-TW'));
  await page.goto('/?usage#audit');
  await expect(page.getByText('用量與稽核', { exact: true }).first()).toBeVisible();
  await expect(page.getByText('尚無模型呼叫記錄', { exact: true }).first()).toBeVisible();
});

test('phase C · a short style description is enough to save and reopen a style card', async ({
  page,
  request,
}) => {
  const { go } = await seed(page, request);
  await go();
  await page.getByRole('button', { name: '素材库 L', exact: true }).click();
  await page.getByText('风格', { exact: true }).first().click();
  await page.getByText('萃取/新建', { exact: true }).first().click();
  const title = page.getByPlaceholder('例如，雨夜车站');
  await expect(page.getByText(/示例 · 冷蓝基调/)).toHaveCount(0);
  await expect(page.getByText(/从参考图或文字提取风格/)).toContainText('可能产生费用');
  await title.fill('月台微光');
  const desc = page.getByPlaceholder(/例如，冷蓝基调/);
  await desc.fill('冷蓝基调和一盏暖灯');
  await expect(page.locator('strong').filter({ hasText: '月台微光' })).toBeVisible();
  await expect(page.getByRole('button', { name: '一键萃取风格基因' })).toBeHidden();
  await page.getByRole('button', { name: '保存风格卡', exact: true }).click();
  await expect(title).toBeHidden();
  await page.getByTitle('编辑风格卡').first().click();
  await expect(title).toHaveValue('月台微光');
  await expect(desc).toHaveValue('冷蓝基调和一盏暖灯');
});

test('phase C · audit preserves date and access when grouping attempts and exporting', async ({
  page,
  request,
}) => {
  const { me } = await seed(page, request);
  execFileSync(
    '.venv/bin/python',
    [
      '-c',
      `
import asyncio, sys
from app.core.database import get_session_factory
from app.models.audit import UsageAuditLog
async def example():
    async with get_session_factory()() as db:
        for i,status in enumerate(['success']*10 + ['failed']*2 + ['cancelled','running']):
            db.add(UsageAuditLog(user_id=sys.argv[1],status=status,run_id="station" if i>=9 else "earlier",
                  provider="deepseek",model_id="example",category="agent_chat",
                  cost_basis="unknown" if i>=12 else "exact_usage",cost_cny=0 if i>=12 else 0.1))
        await db.commit()
asyncio.run(example())
`,
      me.user.id,
    ],
    { cwd: '../backend' },
  );
  await page.goto('/?run#audit');
  await expect(page.getByText('成功率 83.3%', { exact: true })).toBeVisible();
  await expect(page.getByText(/10 \/ 12 .*仅计成功与失败/)).toBeVisible();
  const status = page.getByLabel('按状态筛选');
  await status.selectOption('failed');
  const rows = page.locator('tbody tr');
  await expect(rows).toHaveCount(2);
  await rows.first().click();
  const inspect = page.getByRole('button', { name: /查看本次创作/ });
  const grouped = page.waitForRequest(
    (r) =>
      r.url().includes('/audit/summary?') && new URL(r.url()).searchParams.get('run_id') === 'station',
  );
  await inspect.click();
  const query = new URL((await grouped).url()).searchParams;
  await expect(rows).toHaveCount(5);
  await expect(page.getByText('成功率 33.3%', { exact: true })).toBeVisible();
  const exported = page.waitForRequest((r) => r.url().includes('/audit/export?'));
  await page.getByRole('button', { name: '导出 CSV' }).click();
  const exportParams = new URL((await exported).url()).searchParams;
  expect(Object.fromEntries(exportParams)).toEqual(Object.fromEntries(query));
  // A failed transition to a different filter must not leave the last run's numbers on screen.
  await page.route('**/audit/summary?*', route => route.fulfill({ status: 503, json: { detail: '暂时无法统计' } }), { times: 1 });
  await page.getByRole('button', { name: '退出本次创作' }).click();
  await expect(rows).toHaveCount(14);
  await expect(page.getByText('暂时无法统计').first()).toBeVisible();
  await expect(page.getByText('成功率 33.3%', { exact: true })).toHaveCount(0);
  await page.getByRole('button', { name: '重试', exact: true }).first().click();
  await expect(page.getByText('成功率 83.3%', { exact: true })).toBeVisible();
});

test('phase C · on phone entry a single note fits beside the canvas tools', async ({ page, request }) => {
  const { create, go, card } = await seed(page, request);
  const { id } = await create({ title: '旅程', output: { text: '晚安' } });
  await page.setViewportSize({ width: 390, height: 780 });
  await go();
  await expect(card(id)).toBeVisible();
  const rail = page.locator('[data-creation-rail]');
  await expect.poll(async () => {
    const tools = await rail.boundingBox();
    const box = await card(id).boundingBox();
    return !!tools && !!box && box.x >= tools.x + tools.width && box.x + box.width <= 390;
  }).toBe(true);
});

test('versioned delivery shows existing work, stale revisions and missing files after reload', async ({ page, request }) => {
  const { go, create, route } = await seed(page, request);
  const note = await create({ title: '广播台词', output: { text: '欢迎到站', active_version: 1 } });
  const edited = await create({ title: '已改正文', output: { text: '欢迎出站', active_version: 1 } });
  const old = await create({ title: '已换版旁白', output: { text: '新台词', active_version: 2 } });
  execFileSync('.venv/bin/python', ['-c', `
import asyncio, sys
from sqlalchemy import select
from app.core.database import get_session_factory
from app.models.thread import Thread, Message
from app.models.canvas import CanvasNode
from app.orchestration.generation_contract import content_key
async def seed_delivery():
    async with get_session_factory()() as db:
        thread = await db.scalar(select(Thread).where(Thread.canvas_id==sys.argv[1]))
        from app.agents.delivery import preview_checksum
        note,old,edited=sys.argv[2:]
        node=await db.get(CanvasNode,note)
        item=dict(version=1,content=content_key(node),preview_checksum=preview_checksum(node),origin="existing",evidence="已有正文")
        action=dict(action="present_deliverables",label="广播交付包",node_ids=[note,old,edited],
            receipts={note:item,old:item,edited:item},unavailable=["背景音未完成"])
        db.add(Message(thread_id=thread.id,sender_role="assistant",content="广播台词可用",
            metadata_json={"client_actions":[action]}))
        await db.commit()
asyncio.run(seed_delivery())`, route.split('/').at(-1)!, note.id, old.id, edited.id], { cwd: '../backend' });
  await page.setViewportSize({ width: 1440, height: 900 });
  await go();
  for (const round of [1, 2]) {
    if (round === 2) await page.reload();
    const panel = page.getByRole('button', { name: 'Agent 面板', exact: true });
    await expect(panel).toBeVisible();
    if (await panel.getAttribute('aria-pressed') === 'false') await panel.click();
    await expect(page.getByText('广播交付包', { exact: true }).first()).toBeVisible();
    await expect(page.getByText('已有素材 · v1 · 已有正文').first()).toBeVisible();
    await expect(page.getByText('背景音未完成').first()).toBeVisible();
    await expect(page.getByText(/已换版旁白 · 已切换版本/).first()).toBeVisible();
    await expect(page.getByText(/已改正文 · 内容已变更/).first()).toBeVisible();
  }
  const download = page.waitForEvent('download');
  await page.getByRole('button', { name: '一键打包下载' }).first().click();
  const file = await download;
  expect(file.suggestedFilename()).toMatch(/\.zip$/);
  expect(await file.failure()).toBeNull();
});

for (const locks of [true, false]) test('six tabs share notifications, keep separate canvases responsive and hand off when the owner closes (locks=' + locks + ')', async ({ page, context, request }) => {
  test.skip(process.env.LUMEN_BENCH !== '1', 'Uses six real editor tabs');
  test.setTimeout(90_000);
  if (!locks) await context.addInitScript(() => Object.defineProperty(navigator, 'locks', { value: undefined }));
  const { go } = await seed(page, request);
  const owners: Page[] = [];
  const events = new Set<Page>();
  context.on('response', response => {
    if (response.ok() && response.url().endsWith('/notifications/stream')) owners.push(response.frame().page());
    if (response.ok() && response.url().endsWith('/events')) events.add(response.frame().page());
  });
  await go();
  await expect.poll(() => owners.at(-1) === page).toBe(true);
  const first = page.locator('textarea[data-reception-input]');
  await first.fill('第一个标签的本地草稿');
  const editors = [page];
  for (const size of [1, 2, 4, 5, 6]) {
    while (editors.length < size) {
      const tab = await context.newPage();
      editors.push(tab);
      await tab.goto(page.url());
      await expect(tab.getByRole('main').getByRole('button', { name: 'Review', exact: true })).toBeVisible();
      await expect(tab.locator('textarea[data-reception-input]')).toHaveValue('');
    }
    await expect.poll(() => events.size, { timeout: 15_000 }).toBe(size);
    const sample = await page.evaluate(async n => {
      const path = '/api/v1/health?tabs=' + n;
      const res = await fetch(path, { cache: 'no-store', signal: AbortSignal.timeout(8000) });
      await res.text();
      const perf = performance.getEntriesByName(new URL(path, location.href).href).at(-1) as PerformanceResourceTiming;
      return { n, status: res.status, protocol: perf?.nextHopProtocol,
        queueMs: perf ? Math.round(perf.requestStart - perf.fetchStart) : null,
        totalMs: perf ? Math.round(perf.duration) : null };
    }, size);
    console.log('Tab timing', JSON.stringify(sample));
    expect(sample.status).toBe(200);
    expect(new Set(owners).size).toBe(1);
  }
  await expect(first).toHaveValue('第一个标签的本地草稿');
  const next = editors[1];
  const otherDraft = next.locator('textarea[data-reception-input]');
  await otherDraft.fill('第二个标签的本地草稿');
  await page.close();
  await expect.poll(() => owners.some(tab => tab !== page && !tab.isClosed())).toBe(true);
  await expect(otherDraft).toHaveValue('第二个标签的本地草稿');
  await next.reload();
  await expect(otherDraft).toHaveValue('第二个标签的本地草稿');
});

test('canvas 3C counts wired and unwired uses and opens the exact cut without writing', async ({ page, request }) => {
  const { go, create, card, route, headers } = await seed(page, request);
  const img = await page.screenshot();
  await page.route('**/station-*.png', r => r.fulfill({ body: img, contentType: 'image/png' }));
  const versions = [1, 2].map(version => ({ id: 'i' + version, version, url: '/station-' + version + '.png',
    width: 1440, height: 900, mime_type: 'image/png', prompt: '开场' }));
  const src = await create({ node_type: 'image', title: '纸船',
    output: { ...versions[0], active_version: 1, active_version_id: 'i1', versions } });
  const projects = [];
  for (const name of ['甲', '乙']) {
    const clip = { node_id: src.id, media_type: 'image', source_version: 1, out_sec: 3 };
    const project = await create({ node_type: 'video', position_x: 680, position_y: projects.length ? 520 : 100,
      title: '纸船工程' + name, status: 'idle', config: { timeline_spec: {
        revision: 4, video_clips: [{ ...clip, clip_id: 'first', title: '开场' },
          { ...clip, clip_id: 'last', title: name + '片尾' }] } } });
    projects.push(project.id);
  }
  expect((await request.post(route + '/edges', {
    headers, data: { source_node_id: src.id, target_node_id: projects[0] },
  })).ok()).toBeTruthy();
  await go();
  await card(src.id).click();
  await page.getByRole('button', { name: '全屏查看', exact: true }).click();
  const full = page.getByRole('dialog', { name: /全屏审片/ });
  await full.getByText('预览 v2', { exact: true }).click();
  const promote = full.getByText('将 v2 设为主版', { exact: true });
  await promote.click();
  const review = page.getByRole('dialog', { name: /设为主版本/ });
  await expect(review).toContainText('使用于 2 个工程 · 4 处');
  await expect(review).toContainText('画布出线 1 条');
  await expect(review.getByText('记录 v1 · 待复核')).toHaveCount(4);
  await page.keyboard.press('Escape');
  await expect(review).toHaveCount(0);
  await expect(promote).toBeFocused();
  await promote.click();
  await review.getByRole('button', { name: /V1 镜头 2 乙片尾/ }).click();
  const editor = page.getByRole('dialog', { name: /Timeline Studio/ });
  // Focusing a clip switches to its inspector, where the export form is unmounted.
  await expect(editor.locator('[data-selected-clip="last"]')).toBeVisible();
  await expect(editor.locator('header').getByText('· 纸船工程乙', { exact: true })).toBeVisible();
  await expect(editor.getByText('00:03.00', { exact: true }).first()).toBeVisible();
  await expect(editor.getByRole('button', { name: '撤销', exact: true })).toBeDisabled();
  await editor.getByText('成片导出', { exact: true }).click();
  await expect(editor.getByPlaceholder(/成片工程/)).toHaveValue('纸船工程乙');
  const nodes = async () => (await (await request.get(route, { headers })).json()).nodes;
  expect((await nodes()).find((n: { id: string }) => n.id === src.id).output.active_version).toBe(1);

  await page.keyboard.press('Escape');
  await expect(editor).toBeHidden();
  await card(src.id).getByTitle(/切换历史版本/).click();
  await page.locator('[data-lumen-popover="version"]').getByRole('button', { name: '将 v2 设为主版' }).click();
  await expect(review).toContainText('使用于 2 个工程 · 4 处');
  await review.getByRole('button', { name: '设为主版本' }).click();
  await expect.poll(async () => (await nodes()).find((n: { id: string }) => n.id === src.id).output.active_version).toBe(2);
  for (const id of projects) {
    const snapshot = (await nodes()).find((n: { id: string }) => n.id === id).config.timeline_spec;
    expect(snapshot.revision).toBe(4);
    expect(snapshot.video_clips.map((clip: { source_version: number }) => clip.source_version)).toEqual([1, 1]);
  }
  await card(src.id).getByTitle(/切换历史版本/).click();
  await page.locator('[data-lumen-popover="version"]').getByRole('button', { name: '将 v1 设为主版' }).click();
  await expect(review.getByText('记录 v1 · 切换后匹配')).toHaveCount(4);
});

test('canvas 3C verifies a reused image once and aligns both shots without changing timing', async ({ page, request }) => {
  const { go, create, route, headers } = await seed(page, request);
  const image = await create({ node_type: 'image', title: '窗外',
    output: { url: '/window.png', active_version: 2, mime_type: 'image/png' } });
  const clip = { node_id: image.id, media_type: 'image', source_version: 1, out_sec: 3 };
  const cut = await create({ node_type: 'video', title: '两处引用', status: 'idle', position_x: 650,
    config: { timeline_spec: { revision: 4, video_clips: [
      { ...clip, clip_id: 'opener' }, { ...clip, clip_id: 'end', out_sec: 4 },
    ] } } });
  const path = route + '/nodes/' + cut.id + '/timeline';
  const checks: string[][] = [];
  page.on('request', req => {
    const url = new URL(req.url());
    if (url.pathname === path && url.searchParams.has('source_id')) checks.push(url.searchParams.getAll('source_id'));
  });
  await go();
  await page.getByTitle(/分镜剪辑台 · 多轨/).click();
  const editor = page.getByRole('dialog', { name: /Timeline Studio/ });
  await editor.getByRole('button', { name: '全部对齐' }).click();
  const read = async () => (await (await request.get(path, { headers })).json()).timeline_spec;
  await expect.poll(async () => (await read()).revision).toBe(5);
  expect(checks).toEqual([[image.id]]);
  expect((await read()).video_clips).toMatchObject([{ source_version: 2, out_sec: 3 }, { source_version: 2, out_sec: 4 }]);
  await expect(editor.getByRole('button', { name: '全部对齐' })).toHaveCount(0);
});

async function shortVoice(page: Page, request: APIRequestContext) {
  const { go, create, route, headers } = await seed(page, request);
  const voice = await create({ node_type: 'audio', title: '广播母带',
    output: { url: '/voice.wav', duration: 3.63, active_version: 2, active_version_id: 'vo2', versions: [
      { version: 2, id: 'vo2', url: '/voice.wav', duration: 3.63 },
      { version: 3, id: 'vo3', url: '/replacement.wav', duration: 1.7 },
    ] } });
  const project = await create({ node_type: 'video', title: '待核工程', status: 'idle', position_x: 720,
    config: { timeline_spec: { revision: 4, schema_version: 1,
      video_clips: [{ node_id: 'offline', title: '车门', clip_id: 'v1', out_sec: 8, source_version: 1 }],
      voice_clips: [{ node_id: voice.id, title: '广播母带', clip_id: 'vo1', out_sec: 6.43, start_sec: 0,
        source_duration_sec: 6.43, source_version: 1, anchor_clip_id: 'v1' }],
      sfx_clips: [{ source_type: 'builtin_sfx', sfx_id: 'sfx://whoosh_fast_01', clip_id: 'sfx', start_sec: 2, out_sec: 0.7 }],
    } } });
  const path = route + '/nodes/' + project.id + '/timeline';
  const saves: Record<string, unknown>[] = [];
  page.on('request', req => {
    if (req.method() === 'PUT' && req.url().endsWith(path + '-draft')) saves.push(req.postDataJSON());
  });
  await go();
  await page.getByTitle(/分镜剪辑台 · 多轨/).click();
  const editor = page.getByRole('dialog', { name: /Timeline Studio/ });
  const review = page.getByRole('dialog', { name: '核对素材对齐' });
  await editor.getByRole('button', { name: '全部对齐' }).click();
  await expect(review).toContainText('出点 6.43 → 3.63 秒，缩短 2.80 秒');
  await expect(review).toContainText('车门 · 离线，保留片段');
  await expect(review).not.toContainText('音效');
  return { editor, review, saves, path, headers, voicePath: route + '/nodes/' + voice.id,
    read: async () => (await (await request.get(path, { headers })).json()).timeline_spec };
}

test('canvas 3C previews short audio, cancels without edits and undoes a single saved alignment', async ({ page, request }) => {
  const { editor, review, saves, read } = await shortVoice(page, request);
  await page.keyboard.press('Escape');
  await expect(review).toBeHidden();
  await expect(editor.getByRole('button', { name: '撤销', exact: true })).toBeDisabled();
  expect(saves).toEqual([]);
  await editor.getByRole('button', { name: /素材已更新.*重新对齐/ }).click();
  await review.getByRole('button', { name: '确认对齐' }).click();
  await expect.poll(async () => (await read()).revision).toBe(5);
  expect(saves).toHaveLength(1);
  expect(saves[0].expected_revision).toBe(4);
  const edited = await read();
  expect(edited.voice_clips[0]).toMatchObject({ source_version: 2, out_sec: 3.63 });
  expect(edited.video_clips[0].node_id).toBe('offline');
  expect(edited.sfx_clips[0].sfx_id).toBe('sfx://whoosh_fast_01');
  await editor.getByRole('button', { name: '撤销', exact: true }).click();
  await expect.poll(async () => (await read()).revision).toBe(6);
  expect((await read()).voice_clips[0]).toMatchObject({ source_version: 1, out_sec: 6.43 });
});

test('canvas 3C rechecks the server revision before applying an old trim preview', async ({ page, request }) => {
  const { review, saves, path, headers, read } = await shortVoice(page, request);
  const latest = await read();
  const remote = await request.put(path + '-draft', { headers, data: {
    expected_revision: 4, timeline_spec: { ...latest, voice_clips: [{ ...latest.voice_clips[0], out_sec: 5.72 }] },
  } });
  expect(remote.ok()).toBeTruthy();
  await review.getByRole('button', { name: '确认对齐' }).click();
  await expect(review.getByRole('alert')).toContainText('云端工程修订已变化');
  expect(saves).toEqual([]);
  await review.getByRole('button', { name: '取消' }).click();
  expect((await read()).voice_clips[0]).toMatchObject({ out_sec: 5.72, source_version: 1 });
});

test('canvas 3C rejects a replaced source even when the remote project revision is unchanged', async ({ page, request }) => {
  // The editor may be waiting for its event stream to reconnect during confirmation.
  await page.route('**/canvases/*/events', route => route.abort('connectionfailed'));
  const { editor, review, saves, voicePath, headers, read } = await shortVoice(page, request);
  const remote = await request.patch(voicePath, { headers, data: {
    output: { active_version: 3, active_version_id: 'vo3' },
  } });
  expect(remote.ok()).toBeTruthy();
  expect((await remote.json()).output).toMatchObject({ url: '/replacement.wav', duration: 1.7, active_version: 3 });
  await review.getByRole('button', { name: '确认对齐' }).click();
  await expect(review.getByRole('alert')).toContainText('素材');
  await review.getByRole('button', { name: '取消' }).click();
  await expect(editor.getByRole('button', { name: '撤销', exact: true })).toBeDisabled();
  expect((await read()).revision).toBe(4);
  expect(saves).toEqual([]);
});

test('canvas 3C cancels single-clip alignment while its revision read is still in flight', async ({ page, request }) => {
  const { editor, review, saves, read } = await shortVoice(page, request);
  await review.getByRole('button', { name: '取消' }).click();
  await editor.locator('div[class*="group/aclip"]').filter({ hasText: '广播母带' }).click();
  await editor.getByRole('button', { name: '重新对齐', exact: true }).click();
  const checking = Promise.withResolvers<void>();
  const release = Promise.withResolvers<void>();
  const replied = Promise.withResolvers<void>();
  await page.route('**/nodes/*/timeline?source_id=*', async route => {
    const response = await route.fetch();
    checking.resolve();
    await release.promise;
    await route.fulfill({ response });
    replied.resolve();
  }, { times: 1 });
  try {
    await review.getByRole('button', { name: '确认对齐' }).click();
    await checking.promise;
    await review.getByRole('button', { name: '取消' }).click();
  } finally {
    release.resolve();
  }
  await replied.promise;
  await expect(review).toBeHidden();
  await expect(editor.getByRole('button', { name: '撤销', exact: true })).toBeDisabled();
  expect((await read()).revision).toBe(4);
  expect(saves).toEqual([]);
});

test('canvas 3C separates references, derived copies and conditional downstream work', async ({ page, request }) => {
  const { go, create, card, route, headers } = await seed(page, request);
  const versions = [1, 2].map(version => ({ id: 'i' + version, version, url: '/station-' + version + '.png',
    width: 1440, height: 900, mime_type: 'image/png', prompt: '开场' }));
  const src = await create({ node_type: 'image', title: '雨站',
    output: { ...versions[1], active_version: 2, active_version_id: 'i2', versions } });
  const input = await create({ node_type: 'image', title: '下一镜', position_x: 550 });
  const child = await create({ node_type: 'image', title: '海报', position_x: 990 });
  await create({ node_type: 'image', title: '下一镜', position_x: 110, position_y: 470 });
  const copy = await create({ node_type: 'image', title: '裁剪', position_x: 580, position_y: 460,
    output: { url: '/copy.png', origin_node_id: src.id, origin_version: 2 } });
  await create({ node_type: 'image', title: '副本', position_x: 980, position_y: 460,
    output: { url: '/export.png', origin_node_id: src.id, origin_version: 1 } });
  for (const [a, b, meta] of [[src.id, input.id, { slot: 'reference' }], [input.id, child.id, {}],
      [src.id, copy.id, { relation: 'derived' }]]) {
    expect((await request.post(route + '/edges', {
      headers, data: { source_node_id: a, target_node_id: b, edge_meta: meta },
    })).ok()).toBeTruthy();
  }
  await go();
  await card(src.id).click();
  await card(src.id).getByTitle(/切换历史版本/).click();
  await page.locator('[data-lumen-popover="version"]').getByRole('button', { name: '将 v1 设为主版' }).click();
  const review = page.getByRole('dialog', { name: /设为主版本/ });
  await expect(review).toContainText('后续参考 1');
  await expect(review.getByRole('button', { name: 'Close' })).toBeFocused();
  await page.keyboard.press('Tab');
  const reference = review.getByText(/下一镜（同名 [12]） · 1 个槽/);
  await expect(reference).toBeFocused();
  const name = (await reference.innerText()).split(' · ')[0];
  await page.keyboard.press('Enter');
  await expect(review.getByText('1. 参考')).toBeVisible();
  await page.keyboard.press('Tab');
  await expect(review.getByText(/历史派生 2/)).toBeFocused();
  await page.keyboard.press('Space');
  await expect(review.getByText('裁剪 · 来源 v2')).toBeVisible();
  await expect(review.getByText('副本 · 来源 v1')).toBeVisible();
  await review.getByRole('button', { name: '查看可能的间接影响' }).click();
  await expect(review.getByText('「' + name + '」更新后，可能影响「海报」')).toBeVisible();
  await review.getByRole('button', { name: '取消' }).click();
});

test('canvas 3D header previews without writing and saves the exact displayed file with both sources', async ({ page, request }) => {
  const { go, create, card, route, headers } = await seed(page, request);
  const img = await page.screenshot();
  await page.route('**/edition-*.png', r => r.fulfill({ body: img, contentType: 'image/png' }));
  const ancestor = await create({ title: '故事起点', position_x: 620, output: { text: '起点' } });
  const versions = [1, 2].map(version => ({ id: 'file' + version, version, url: '/edition-' + version + '.png',
    width: 1440, height: 900, mime_type: 'image/png', prompt: '构图' + version,
    origin_node_id: ancestor.id, origin_version: 3 }));
  const source = await create({ node_type: 'image', title: '山路', config: { prompt: '构图2' },
    output: { ...versions[1], active_version: 2, active_version_id: 'file2', versions } });
  const edits: string[] = [];
  page.on('request', req => {
    if (req.method() === 'PATCH' && req.url().endsWith('/nodes/' + source.id) &&
        req.postDataJSON().output) edits.push(req.postData()!);
  });
  await go();
  const preview = async () => {
    await card(source.id).hover();
    await card(source.id).getByTitle(/切换历史版本/).click();
    await expect(page.getByRole('button', { name: '将 v1 设为主版' })).toBeVisible();
    await page.getByRole('button', { name: '只看 v1' }).click();
  };
  await preview();
  const dialog = page.getByRole('dialog', { name: /全屏审片/ });
  await expect(dialog.getByTitle('点击复制提示词')).toHaveText('构图1');
  await expect(dialog.getByText('来源「故事起点」 v3')).toBeVisible();
  await page.keyboard.press('Escape');
  await expect(dialog).toBeHidden();
  await preview();
  const saved = page.waitForResponse(r => r.url().endsWith(route + '/nodes') && r.request().method() === 'POST');
  await dialog.getByRole('button', { name: '另存 v1 为新节点' }).click();
  const response = await saved;
  expect(response.ok()).toBeTruthy();
  const copy = await response.json();
  const nodes = (await (await request.get(route, { headers })).json()).nodes;
  const original = nodes.find((n: { id: string }) => n.id === source.id);
  expect(original.output).toMatchObject({ active_version: 2, url: '/edition-2.png' });
  expect(original.config.prompt).toBe('构图2');
  expect(edits).toEqual([]);
  expect(copy.id).not.toBe(source.id);
  const result = nodes.find((n: { id: string }) => n.id === copy.id).output;
  expect(result.active_version).toBe(1);
  expect(result.versions).toHaveLength(1);
  for (const file of [result, result.versions[0]]) {
    expect(file).toMatchObject({ url: '/edition-1.png', origin_node_id: source.id,
      origin_version: 1, ancestor_node_id: ancestor.id, ancestor_version: 3, operation: '版本拆分' });
    expect(file.id).not.toBe('file1');
  }
});

test('canvas 3D reopening a saved historical render restores its own cut, not the source draft', async ({ page, request }) => {
  const { go, create, card, headers, route } = await seed(page, request);
  const still = await create({ node_type: 'image', title: '站台', position_x: -400,
    output: { url: '/platform.png', width: 1280, height: 720 } });
  const spec = { revision: 7, fps: 30, video_clips: [
    { node_id: still.id, media_type: 'image', clip_id: 'opening', out_sec: 3 },
  ] };
  const source = await create({ node_type: 'video', title: '列车', config: { timeline_spec: { ...spec, revision: 10, fps: 24 } },
    output: { active_version: 2, url: '/second.mp4', versions: [
      { id: 'first', version: 1, url: '/first.mp4', timeline_spec: spec },
      { id: 'second', version: 2, url: '/second.mp4' },
    ] } });
  await go();
  await card(source.id).hover();
  await card(source.id).getByTitle(/切换历史版本/).click();
  const created = page.waitForResponse(r => r.url().endsWith(route + '/nodes') && r.request().method() === 'POST');
  await page.getByRole('button', { name: '另存 v1 为新节点' }).click();
  const copy = await (await created).json();
  expect(copy.config.timeline_spec).toMatchObject({ ...spec, revision: 1 });
  expect(copy.output.versions[0]).toMatchObject({ version: 1, rendered_revision: 1, origin_node_id: source.id });
  const again = await request.get(route + '/nodes/' + copy.id + '/timeline?version=1', { headers });
  expect((await again.json()).timeline_spec).toMatchObject({ ...spec, revision: 1 });
  await page.reload();
  await card(copy.id).click({ position: { x: 24, y: 18 } });
  await page.getByTitle('打开多轨分镜剪辑台精修此成片工程').click({ timeout: 8000 });
  const editor = page.getByRole('dialog', { name: /Timeline Studio/ });
  await expect(editor.getByLabel('输出帧率')).toHaveValue('30');
  await expect(editor.getByText('草稿已保存 · r1', { exact: true })).toBeVisible();
  const original = await request.get(route + '/nodes/' + source.id + '/timeline', { headers });
  expect((await original.json()).timeline_spec).toMatchObject({ revision: 10, fps: 24 });
});

test('canvas 3D a rename during render survives completion and is persisted to the new project', async ({ page, request }) => {
  const { go, me, create, headers, route } = await seed(page, request);
  const img = await page.screenshot();
  await page.route('**/dawn.png', r => r.fulfill({ body: img, contentType: 'image/png' }));
  await create({ node_type: 'image', title: '天光', output: { url: '/dawn.png', width: 1280, height: 720 } });
  const release = Promise.withResolvers<void>();
  let project = '';
  await page.route('**/timeline-render', async r => {
    const payload = r.request().postDataJSON();
    const saved = await create({ node_type: 'video', title: payload.title, position_x: 580,
      config: { timeline_spec: { ...payload.timeline_spec, revision: 1 } } });
    project = saved.id;
    await r.fulfill({ json: { job_id: 'slow', status: 'queued' } });
  });
  await page.route('**/render-jobs/slow', async r => {
    await release.promise;
    await r.fulfill({ json: { job_id: 'slow', kind: 'render', quality: 'final', save_mode: 'new_node',
      status: 'done', progress: 100, error: null, user_id: me.user.id, canvas_id: route.split('/').at(-1),
      result: { node_id: project, revision: 1, url: '/cut.mp4' } } });
  });
  await go();
  await page.getByTitle(/分镜剪辑台 · 多轨/).click();
  const editor = page.getByRole('dialog', { name: /Timeline Studio/ });
  const title = editor.getByPlaceholder(/· 成片工程/);
  await editor.getByRole('button', { name: '导出成片 MP4', exact: true }).first().click();
  try {
    await expect.poll(() => project).not.toBe('');
    await title.fill('最新片名');
  } finally {
    release.resolve();
  }
  await expect.poll(async () => {
    const doc = await (await request.get(route + '/nodes/' + project + '/timeline', { headers })).json();
    return doc.title;
  }).toBe('最新片名');
  await expect(title).toHaveValue('最新片名');
});

test('canvas 3D compares the original slots and plays one real WAV at a time with byte-exact download', async ({ page, request }) => {
  const { go, create, card, route } = await seed(page, request);
  const files: Buffer[] = [];
  const ids: string[] = [];
  const calls: Record<string, unknown>[] = [];
  await page.route('**/settings/providers', r =>
    r.fulfill({ json: { fields: {}, deepseek_enabled: true, ark_enabled: false } }));
  await page.route('**/canvases/*/runs', r => {
    if (r.request().method() !== 'POST') return r.continue();
    calls.push(r.request().postDataJSON());
    return r.fulfill({ json: { run_id: 'choices', status: 'queued' } });
  });
  for (const [index, seconds] of [4, 6].entries()) {
    const url = '/audition-' + index + '.wav';
    const body = execFileSync('.venv/bin/python', ['-c', 'import io,wave,sys; b=io.BytesIO(); w=wave.open(b,"wb"); w.setparams((1,2,8000,0,"NONE","")); w.writeframes(bytes(16000*int(sys.argv[1]))); w.close(); sys.stdout.buffer.write(b.getvalue())',
      String(seconds)], { cwd: '../backend' });
    files.push(body);
    await page.route('**' + url, r => r.fulfill({ body, contentType: 'audio/wav' }));
    ids.push((await create({ title: '旁白', node_type: 'audio', position_x: 120 + index * 490,
      output: { url, mime_type: 'audio/wav', duration: seconds, active_version: 2 - index } })).id);
  }
  execFileSync('.venv/bin/python', ['-c', `
import asyncio, sys
from sqlalchemy import select
from app.core.database import get_session_factory
from app.models.thread import Thread, Message
from app.models.canvas import CanvasNode
from app.core.media_receipt import content_key, preview_checksum
async def seed_choices():
    async with get_session_factory()() as db:
        thread = await db.scalar(select(Thread).where(Thread.canvas_id==sys.argv[1]))
        receipts={}
        for nid in sys.argv[2:]:
            n=await db.get(CanvasNode,nid)
            receipts[nid]=dict(version=1,content=content_key(n),preview_checksum=preview_checksum(n))
        action=dict(action="compare_candidates",label="旁白比稿",node_ids=["removed",*sys.argv[2:]],
            options=["已移除","停顿短","停顿长"],receipts=receipts)
        db.add(Message(thread_id=thread.id,sender_role="assistant",content="请试听",
            metadata_json={"client_actions":[action]}))
        await db.commit()
asyncio.run(seed_choices())`, route.split('/').at(-1)!, ...ids], { cwd: '../backend' });
  await go();
  const panel = page.getByRole('button', { name: 'Agent 面板', exact: true });
  await expect(panel).toBeVisible();
  if (await panel.getAttribute('aria-pressed') === 'false') await panel.click();
  await expect(page.getByText('旁白比稿', { exact: true }).first()).toBeVisible();
  const choice = (letter: string) => page.getByRole('button', { name: '选择方案 ' + letter }).first();
  await expect(choice('A')).toHaveCount(0);
  await expect(choice('B')).toBeVisible();
  await expect(page.getByText(/评价基于 v1 · 当前 v2/).first()).toBeVisible();
  const clip = (i: number) => page.locator('audio[src$="audition-' + i + '.wav"]:visible').first();
  for (const i of [0, 1, 0]) {
    await clip(i).evaluate((a: HTMLAudioElement) => a.play());
    await expect.poll(() => clip(i).evaluate((a: HTMLAudioElement) => a.currentTime)).toBeGreaterThan(0.05);
    expect(await clip(i).evaluate((a: HTMLAudioElement) => a.duration)).toBe(4 + i * 2);
    expect(await clip(1 - i).evaluate((a: HTMLAudioElement) => a.paused && a.currentTime === 0)).toBe(true);
  }
  await card(ids[1]).getByRole('button', { name: '播放', exact: true }).click();
  await expect.poll(() => clip(0).evaluate((a: HTMLAudioElement) => a.paused && a.currentTime === 0)).toBe(true);
  await card(ids[1]).click({ position: { x: 24, y: 18 } });
  const downloadButton = page.getByRole('button', { name: '下载音频' }).first();
  await expect(downloadButton).toBeVisible();
  const download = page.waitForEvent('download');
  await downloadButton.click();
  const { readFile } = await import('node:fs/promises');
  const bytes = await readFile(await (await download).path());
  expect(bytes.equals(files[1])).toBe(true);
  await choice('B').click();
  expect(calls).toEqual([]);
  await page.getByRole('button', { name: '确认选稿' }).first().click();
  await expect.poll(() => calls.length).toBe(1);
  expect(calls[0]).toMatchObject({
    selected_node_ids: [ids[0]], message: expect.stringContaining('仅确认此版 v2'),
    turn_binding: { candidate: { slot: 'B', node_id: ids[0], version: 2, evaluation_version: 1, confirm_only: true } },
  });
  expect(calls[0]).not.toHaveProperty('focused_node_ids');
});

test('canvas 3D tracks a render after close, suspends away, resumes only at home and retires it', async ({ page, request }) => {
  const { go, create, route, me, headers } = await seed(page, request);
  const other: string[] = [];
  for (const title of ['空白甲', '空白乙']) other.push((await (await request.post('/api/v1/canvases',
    { headers, data: { title } })).json()).id);
  const png = await page.screenshot();
  await page.route('**/still.png', r => r.fulfill({ body: png, contentType: 'image/png' }));
  const image = await create({ node_type: 'image', title: '窗外', output: { url: '/still.png',
    width: 1440, height: 900, active_version: 1, mime_type: 'image/png' } });
  await create({ node_type: 'video', title: '晨光', status: 'idle', position_x: 650,
    config: { timeline_spec: { revision: 4, video_clips: [
      { node_id: image.id, media_type: 'image', source_version: 1, out_sec: 3, clip_id: 'opener' },
    ] } } });
  let done = false;
  const reads: string[] = [];
  const posts: string[] = [];
  const id = route.split('/').at(-1)!;
  const job = { job_id: 'render-original', canvas_id: id, user_id: me.user.id, kind: 'render', quality: 'final',
    save_mode: 'update_node', progress: 40, status: 'running', result: null, error: null };
  await page.route('**/timeline-render', r => {
    posts.push(new URL(r.request().url()).pathname);
    job.save_mode = r.request().postDataJSON().save_mode;
    return r.fulfill({ json: { job_id: job.job_id, status: 'queued' } });
  });
  await page.route('**/render-jobs/*', r => {
    reads.push(new URL(r.request().url()).pathname);
    return r.fulfill({ json: done ? { ...job, status: 'done', result: { url: '/cut.mp4' }, progress: 100 } : job });
  });
  const navigate = async (cid: string, title: string) => {
    await page.evaluate(id => { window.location.hash = '#canvas/' + id; }, cid);
    await expect(page.getByRole('main').getByRole('button', { name: title, exact: true })).toBeVisible();
  };
  await go();
  await page.getByTitle(/分镜剪辑台 · 多轨/).click();
  const editor = page.getByRole('dialog', { name: /Timeline Studio/ });
  await editor.getByRole('button', { name: '导出成片 MP4', exact: true }).first().click();
  await expect.poll(() => posts.length).toBe(1);
  await editor.getByRole('button', { name: '关闭剪辑台' }).click();
  await expect(editor).toBeHidden();
  await expect.poll(() => reads.length).toBe(1);
  await navigate(other[0], '空白甲');
  const away = reads.length;
  // Wait past the 2.5 s poll interval, with the original component still mounted.
  await page.waitForTimeout(2850);
  expect(reads).toHaveLength(away);
  done = true;
  await navigate(id, 'Review');
  await expect.poll(() => reads.length).toBe(away + 1);
  await navigate(other[1], '空白乙');
  await page.waitForTimeout(2850);
  await navigate(id, 'Review');
  await page.waitForTimeout(2850);
  expect(reads).toHaveLength(away + 1);
  expect([...new Set(reads)]).toEqual([route + '/render-jobs/' + job.job_id]);
  expect(posts).toEqual([route + '/timeline-render']);
});

test('canvas 3D an older proxy stays closed after editing while the package completes independently', async ({ page, request }) => {
  const { create, go, me, route } = await seed(page, request);
  const img = await page.screenshot();
  await page.route('**/pines.png', r => r.fulfill({ body: img, contentType: 'image/png' }));
  await create({ node_type: 'image', title: '松林', output: { url: '/pines.png', width: 1440, height: 900 } });
  const reads: string[] = [];
  const release = Promise.withResolvers<void>();
  const job = { canvas_id: route.split('/').at(-1), user_id: me.user.id, save_mode: 'export_only',
    status: 'done', error: null, progress: 100 };
  const packaging = Promise.withResolvers<void>();
  const finishPackage = Promise.withResolvers<void>();
  // Force the first autosave to assign a project ID during the ZIP progress
  // request. The old draft and the saved project share this one export.
  await page.route('**/timeline-draft', async r => {
    await packaging.promise;
    await r.continue();
  });
  await page.route('**/timeline-render', r => r.fulfill({ json: { job_id: 'small', status: 'queued' } }));
  await page.route('**/timeline-export-project', r => r.fulfill({ json: { job_id: 'package' } }));
  await page.route('**/render-jobs/*', async r => {
    const id = new URL(r.request().url()).pathname.split('/').at(-1)!;
    reads.push(id);
    if (id === 'small') await release.promise;
    else {
      packaging.resolve();
      await finishPackage.promise;
    }
    await r.fulfill({ json: { ...job, job_id: id, kind: id === 'small' ? 'render' : 'bundle',
      quality: id === 'small' ? 'proxy' : 'final', result: { url: id === 'small' ? '/preview.mp4' : '/package.zip' } } });
  });
  await go();
  await page.getByTitle(/分镜剪辑台 · 多轨/).click();
  const editor = page.getByRole('dialog', { name: /Timeline Studio/ });
  const start = editor.getByText('精确预览(480P)', { exact: true });
  const playback: string[] = [];
  page.on('request', r => { if (r.url().endsWith('/preview.mp4')) playback.push(r.url()); });
  await start.click();
  try {
    await expect.poll(() => reads).toContain('small');
    const fps = editor.getByLabel('输出帧率');
    const changed = await fps.inputValue() === '24' ? '30' : '24';
    await fps.selectOption(changed);
    await expect(fps).toHaveValue(changed);
  } finally {
    release.resolve();
  }
  await expect(start).toBeEnabled();
  await editor.getByText('工程包 ZIP', { exact: true }).click();
  try {
    await expect(editor.getByText('草稿已保存 · r1', { exact: true })).toBeVisible();
  } finally {
    packaging.resolve();
    finishPackage.resolve();
  }
  await expect(editor.getByText(/FCPXML 工程包已就绪/)).toBeVisible();
  expect(reads).toEqual(['small', 'package']);
  expect(playback).toEqual([]);
  await expect(editor.getByText('重看精确预览', { exact: true })).toHaveCount(0);
  await editor.getByRole('button', { name: '关闭剪辑台' }).click();
  await expect(editor).toBeHidden();
  await page.getByTitle(/分镜剪辑台 · 多轨/).click();
  await expect(editor.getByText('下载 ZIP', { exact: true })).toBeVisible();
  expect(reads).toEqual(['small', 'package']);
});

for (const [width, height] of [
  [390, 844],
  [768, 1024],
  [1280, 720],
  [1440, 900],
]) {
  test.describe('canvas 3E layout at ' + width, () => {
    test.use({ viewport: { width, height }, reducedMotion: 'reduce', actionTimeout: 12_000, navigationTimeout: 15_000 });
    test('preview and search keep focus, cancel without writes and undo one batch', async ({ page, request }) => {
      const { go, create, card, route, headers } = await seed(page, request);
      const fixed = await create({
        title: '保留位置',
        position_x: 32,
        position_y: 46,
        config: { locked: true },
      });
      const a = await create({ title: '整理甲', position_x: 350, position_y: 110 });
      const b = await create({ title: '整理乙', position_x: 665, position_y: 110 });
      const group = await create({
        title: '手摆对照',
        position_x: 10,
        position_y: 10,
        width: 990,
        height: 460,
        config: { is_group: true, member_node_ids: [fixed.id, a.id, b.id] },
      });
      await go();
      // Select through the keyboard so fit-to-view cannot move the click onto a member or the rail.
      await card(group.id).press('Enter');
      await expect(card(group.id)).toHaveClass(/\bselected\b/);
      const arrange = page.getByRole('button', { name: '整理布局' });
      await expect(arrange).toBeVisible();
      const run = page.getByRole('button', { name: '整组执行', exact: true });
      const dialog = page.getByRole('dialog', { name: '整组执行' });
      for (const escape of [false, true]) {
        await run.click();
        await expect(dialog).toBeVisible();
        if (escape) await page.keyboard.press('Escape');
        else await dialog.getByRole('button', { name: '取消' }).click();
        await expect(dialog).toBeHidden();
        await expect(run).toBeFocused();
      }
      const batches: { nodes: { id: string }[]; layout_expected?: Record<string, unknown> }[] = [];
      page.on('request', (r) => {
        if (r.url().endsWith('/nodes/batch') && r.method() === 'PATCH') batches.push(r.postDataJSON());
      });
      const position = () => card(a.id).evaluate((el) => (el as HTMLElement).style.transform);
      const initial = await position();
      const saveBatch = (name: string, action: () => Promise<void>) =>
        test.step(name, async () => {
          const count = batches.length;
          const [response] = await Promise.all([
            page.waitForResponse(
              (r) => r.url().endsWith('/nodes/batch') && r.request().method() === 'PATCH',
              { timeout: 12_000 },
            ),
            action(),
          ]);
          expect(response.status()).toBe(200);
          expect(await response.finished()).toBeNull();
          expect(batches).toHaveLength(count + 1);
        });
      await arrange.click();
      const preview = page.getByRole('dialog', { name: '整理预览' });
      await expect(preview).toContainText('已避开占用的位置');
      await expect(preview).toContainText('1 张保持原位');
      for (const key of ['Tab', 'Tab', 'Tab', 'Shift+Tab']) {
        await page.keyboard.press(key);
        await expect.poll(() => preview.evaluate((el) => el.contains(document.activeElement))).toBe(true);
      }
      await page.keyboard.press('Escape');
      await expect(preview).toHaveCount(0);
      await expect(arrange).toBeFocused();
      await page.keyboard.press('ControlOrMeta+k');
      const search = page.getByRole('dialog', { name: '搜索画布节点' });
      await expect(search.getByRole('textbox')).toBeFocused();
      for (const key of ['Shift+Tab', 'Tab', 'Tab', 'Shift+Tab']) {
        await page.keyboard.press(key);
        await expect.poll(() => search.evaluate((el) => el.contains(document.activeElement))).toBe(true);
      }
      await page.keyboard.press('Escape');
      await expect(search).toHaveCount(0);
      await expect(arrange).toBeFocused();
      expect(batches).toEqual([]);
      await arrange.click();
      await saveBatch('apply layout', () => preview.getByRole('button', { name: '确认整理' }).click());
      await expect(preview).toHaveCount(0);
      await expect(arrange).toBeFocused();
      await expect.poll(position).not.toBe(initial);
      const arranged = await position();
      expect(batches[0].nodes.map((n) => n.id).sort()).toEqual([a.id, b.id, group.id].sort());
      expect(Object.keys(batches[0].layout_expected!).sort()).toEqual(
        [a.id, b.id, fixed.id, group.id].sort(),
      );
      await saveBatch('undo layout', () => page.keyboard.press('ControlOrMeta+z'));
      await expect.poll(position).toBe(initial);
      expect(Object.keys(batches[1].layout_expected!).sort()).toEqual(
        [a.id, b.id, fixed.id, group.id].sort(),
      );
      await saveBatch('redo layout', () => page.keyboard.press('ControlOrMeta+Shift+z'));
      await expect.poll(position).toBe(arranged);
      expect(batches[2].layout_expected).toHaveProperty(fixed.id);
      await saveBatch('restore original positions', () => page.keyboard.press('ControlOrMeta+z'));
      await expect.poll(position).toBe(initial);
      await page.reload();
      await expect(card(a.id)).toBeVisible();
      const data = await (await request.get(route, { headers, timeout: 12_000 })).json();
      for (const original of [a, b, group, fixed]) {
        expect(data.nodes.find((n: { id: string }) => n.id === original.id)).toMatchObject({
          position_x: original.position_x,
          position_y: original.position_y,
          width: original.width,
          height: original.height,
        });
      }
      expect(batches).toHaveLength(4);
    });
  });
}

test('canvas 3E separates review, failure and this-turn receipts, and returns to the previous viewport', async ({
  page,
  request,
}) => {
  const { go, create, card, route } = await seed(page, request);
  await create({ title: '失败', status: 'done' });
  const bad = await create({ title: '同名', status: 'failed', position_x: 600 });
  const pending = await create({ title: '同名', status: 'needs_review', position_x: 1300 });
  execFileSync(
    '.venv/bin/python',
    [
      '-c',
      `
import asyncio,sys
from sqlalchemy import select
from app.core.database import get_session_factory
from app.models.thread import Thread, Message
async def fill():
    async with get_session_factory()() as db:
        thread = await db.scalar(select(Thread).where(Thread.canvas_id==sys.argv[1]))
        db.add(Message(thread_id=thread.id,sender_role="assistant",content="已反馈",
          metadata_json={"run_id":"review-turn","changeset_summary":{"total":1,"updated":1,
          "discussion_updates":1,"changed_node_ids":[sys.argv[2]]}}))
        await db.commit()
asyncio.run(fill())
`,
      route.split('/').at(-1)!,
      pending.id,
    ],
    { cwd: '../backend' },
  );
  await go();
  await expect(card(bad.id)).toBeVisible();
  const transform = () =>
    page.locator('.react-flow__viewport').evaluate((el) => (el as HTMLElement).style.transform);
  await page.getByRole('button', { name: '缩小画布' }).click();
  await page.waitForTimeout(290);
  const initial = await transform();
  await page
    .getByTitle(/搜索节点/)
    .first()
    .click();
  const panel = page.getByRole('dialog', { name: '搜索画布节点' });
  const input = panel.getByRole('textbox');
  await expect(input).toBeFocused();
  const filter = (name: string) => panel.getByRole('button', { name, exact: true }).click();
  await filter('失败');
  await expect(panel.getByText('同名', { exact: true })).toHaveCount(1);
  await input.fill('失败');
  await expect(panel.getByText('未找到匹配的节点')).toBeVisible();
  await input.press('Escape');
  await filter('待确认');
  await expect(panel.getByText('同名', { exact: true })).toHaveCount(1);
  await filter('本轮变更');
  await expect(panel.getByText('同名', { exact: true })).toHaveCount(1);
  await panel.getByText('最近操作优先').click();
  await expect(panel).toContainText('包含移动');
  await input.press('Enter');
  await expect(card(pending.id)).toHaveClass(/selected/);
  await expect.poll(transform).not.toEqual(initial);
  await page.waitForTimeout(520);
  await page.getByRole('button', { name: '返回刚才位置' }).click();
  await expect.poll(transform).toEqual(initial);
});

test('canvas 3E shows one active audio at distant zoom without starting a second clock', async ({
  page,
  request,
}) => {
  const { go, create, card } = await seed(page, request);
  const wav = execFileSync(
    '.venv/bin/python',
    [
      '-c',
      'import io,wave,sys; b=io.BytesIO(); w=wave.open(b,"wb"); w.setparams((1,2,8000,0,"NONE","")); w.writeframes(bytes(320000)); w.close(); sys.stdout.buffer.write(b.getvalue())',
    ],
    { cwd: '../backend' },
  );
  await page.route('**/lod-*.wav', (r) => r.fulfill({ body: wav, contentType: 'audio/wav' }));
  const ids = [];
  for (let i = 0; i < 2; i++) {
    const n = await create({
      node_type: 'audio',
      title: '对白' + i,
      position_x: 140 + i * 470,
      output: { url: '/lod-' + i + '.wav', duration: 20, mime_type: 'audio/wav' },
    });
    ids.push(n.id);
  }
  await page.addInitScript(() => {
    const playing = new Set<HTMLMediaElement>();
    const play = HTMLMediaElement.prototype.play;
    HTMLMediaElement.prototype.play = function () {
      playing.add(this);
      return play.call(this);
    };
    Object.assign(window, {
      runningAudio: () =>
        Array.from(playing)
          .filter((el) => !el.paused)
          .map((el) => el.currentTime),
    });
  });
  await go();
  const clocks = () =>
    page.evaluate(() => (window as unknown as Window & { runningAudio: () => number[] }).runningAudio());
  const original = card(ids[0]);
  await original.getByRole('button', { name: '播放', exact: true }).click();
  await expect.poll(async () => (await clocks())[0]).toBeGreaterThan(0.2);
  const started = (await clocks())[0];
  for (let i = 0; i < 6; i++) {
    await page.getByRole('button', { name: '缩小画布' }).click();
    await page.waitForTimeout(190);
  }
  await expect(original.getByText('播放中', { exact: true })).toBeVisible();
  await expect(card(ids[1]).getByText('播放中')).toHaveCount(0);
  expect(await clocks()).toHaveLength(1);
  expect((await clocks())[0]).toBeGreaterThan(started + 0.8);
  await page.getByTitle('点击重置缩放至 82%').click();
  await original.getByRole('button', { name: '暂停', exact: true }).click();
  await expect.poll(clocks).toEqual([]);
});

test('canvas 3E follows a teammate until local navigation, resumes explicitly and isolates tabs', async ({
  page,
  context,
  request,
}) => {
  const { headers, newUser } = await seed(page, request);
  const other = await newUser('Fellow');
  const team = await (await request.post('/api/v1/teams', { headers, data: { name: '视角测试' } })).json();
  expect(
    (
      await request.post('/api/v1/teams/' + team.id + '/members', {
        headers,
        data: { identifier: other.user.username },
      })
    ).ok(),
  ).toBe(true);
  const { id } = await (
    await request.post('/api/v1/canvases', {
      headers,
      data: { title: '视角同步', space_type: 'team', team_id: team.id },
    })
  ).json();
  const base = '/api/v1/canvases/' + id;
  const result = await request.post(base + '/nodes', {
    headers,
    data: { node_type: 'text', title: '查看远景', position_x: 400, position_y: 500 },
  });
  expect(result.ok()).toBe(true);
  const send = async (x: number) => {
    const r = await request.post(base + '/presence', {
      headers: { Authorization: 'Bearer ' + other.access_token },
      data: { x, y: 76, zoom: 0.75, client_id: 'fellow' },
    });
    expect(r.ok()).toBe(true);
  };
  const tab = await context.newPage();
  const transform = (target: Page = page) =>
    target.locator('.react-flow__viewport').evaluate((el) => (el as HTMLElement).style.transform);
  await send(111);
  for (const target of [tab, page]) {
    await target.goto('/?view=editor#canvas/' + id);
    await expect(target.locator('.react-flow__node').first()).toBeVisible();
  }
  const untouched = await transform(tab);
  await page.getByTitle('在线协作者与编辑权限管理').click();
  await page.getByRole('button', { name: '跟随', exact: true }).click();
  await page.keyboard.press('Escape');
  await expect.poll(() => transform()).toContain('111px');
  await send(221);
  await expect.poll(() => transform()).toContain('221px');
  await page
    .getByTitle(/搜索节点/)
    .first()
    .click();
  const input = page.getByPlaceholder('搜索节点标题、提示词或文本内容...');
  await input.fill('查看远景');
  await input.press('Enter');
  const resume = page.getByRole('button', { name: '继续跟随', exact: true });
  await expect(resume).toBeVisible();
  await page.waitForTimeout(550);
  const chosen = await transform();
  expect(chosen).not.toContain('221px');
  await send(331);
  await send(441);
  await page.waitForTimeout(200);
  expect(await transform()).toBe(chosen);
  await resume.click();
  await expect.poll(() => transform()).toContain('441px');
  await page.getByRole('button', { name: '缩小画布' }).click();
  await expect(resume).toBeVisible();
  await send(551);
  expect(await transform(tab)).toEqual(untouched);
  await tab.close();
});

test('canvas 3E rejects a stale preview when a fixed member moves without a stream event', async ({
  page,
  request,
}) => {
  const { go, create, card, route, headers } = await seed(page, request);
  const fixed = await create({ title: '固定项', position_x: 32, position_y: 46, config: { locked: true } });
  const a = await create({ title: '旧排版', position_x: 522, position_y: 120 });
  const g = await create({
    title: '预览后移卡',
    position_x: 10,
    position_y: 10,
    width: 920,
    height: 470,
    config: { is_group: true, member_node_ids: [a.id, fixed.id] },
  });
  await go();
  await card(g.id).click({ position: { x: 12, y: 24 } });
  await page.getByRole('button', { name: '整理布局' }).click();
  const confirm = page.getByRole('button', { name: '确认整理' });
  await expect(confirm).toBeVisible();
  execFileSync(
    '.venv/bin/python',
    [
      '-c',
      `
import asyncio,sys
from app.core.database import get_session_factory
from app.models.canvas import CanvasNode
async def move():
    async with get_session_factory()() as db:
        node=await db.get(CanvasNode,sys.argv[1])
        node.position_x=111
        await db.commit()
asyncio.run(move())
`,
      fixed.id,
    ],
    { cwd: '../backend' },
  );
  const patch = page.waitForResponse(
    (r) => r.url().endsWith('/nodes/batch') && r.request().method() === 'PATCH',
  );
  await confirm.click();
  expect((await patch).status()).toBe(409);
  await expect
    .poll(() => card(fixed.id).evaluate((el) => (el as HTMLElement).style.transform))
    .toContain('111px');
  await expect
    .poll(() => card(a.id).evaluate((el) => (el as HTMLElement).style.transform))
    .toContain('522px');
  const data = await (await request.get(route, { headers })).json();
  expect(data.nodes.find((n: { id: string }) => n.id === a.id).position_x).toBe(522);
});

test('canvas 3F resolves a quoted exclusion without attaching it and sends the vertical pair in screen order', async ({ page, request }) => {
  const { go, card, create } = await seed(page, request);
  const picture = await page.screenshot();
  await page.route('**/scope-*.png', r => r.fulfill({ body: picture, contentType: 'image/png' }));
  await page.route('**/settings/providers', r =>
    r.fulfill({ json: { fields: {}, deepseek_enabled: true, ark_enabled: false } }));
  const calls: Record<string, unknown>[] = [];
  await page.route('**/canvases/*/runs', r => {
    if (r.request().method() !== 'POST') return r.continue();
    calls.push(r.request().postDataJSON());
    return r.fulfill({ json: { run_id: 'scope', status: 'queued' } });
  });
  const image = (title: string, x: number, y: number, id: string) => {
    const v = { id, version: 1, url: '/scope-' + id + '.png', width: 1440, height: 900, mime_type: 'image/png' };
    return create({ node_type: 'image', title, position_x: x, position_y: y,
      output: { ...v, active_version: 1, active_version_id: id, versions: [v] } });
  };
  const lower = await image('新芽', 120, 530, 'v-low');
  const upper = await image('新芽', 120, 60, 'v-high');
  await image('排除 · 旧稿', 560, 60, 'v-old');
  await go();
  for (const id of [lower.id, upper.id]) {
    await card(id).click({ position: { x: 20, y: 20 } });
    await page.getByRole('button', { name: '+ 引用', exact: true }).click();
  }
  const input = page.locator('textarea[data-reception-input]').last();
  const prompt = '上图只作参考，只改下图的背包。忽略「旧稿」，保留主体。';
  await input.fill(prompt);
  const scope = page.locator('summary').filter({ hasText: '本轮范围' });
  await expect(scope).toContainText('只参考上图');
  await expect(scope).toContainText('修改下图');
  const issue = page.getByRole('status').filter({ hasText: '待核对' });
  await issue.getByRole('button', { name: /旧稿/ }).click();
  const amended = prompt.replace('旧稿', '排除 · 旧稿');
  await expect(input).toHaveValue(amended);
  await expect(issue).toHaveCount(0);
  expect(calls).toEqual([]);
  await input.press('Enter');
  await expect.poll(() => calls.length).toBe(1);
  expect(calls[0]).toMatchObject({
    message: amended, selected_node_ids: [lower.id, upper.id],
    turn_binding: { image_order: [upper.id, lower.id], image_versions: { [upper.id]: 'v-high', [lower.id]: 'v-low' } },
  });
});
