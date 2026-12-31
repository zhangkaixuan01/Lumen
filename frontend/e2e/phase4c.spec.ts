import { expect, test } from '@playwright/test';
import { seed } from './seed';

test('first fit uses the settled stage and does not undo manual zoom', async ({ page, request }) => {
  await page.setViewportSize({ width: 768, height: 900 });
  const { go, create } = await seed(page, request);
  for (const [type, x, y] of [['image', 180, 120], ['text', 585, 120], ['audio', 180, 509], ['video', 585, 509]] as const) {
    await create({ node_type: type, status: 'idle', title: type, position_x: x, position_y: y,
      ...(['image', 'video'].includes(type) ? { width: 368, height: 207 } : {}) });
  }
  await go();
  const viewport = page.locator('.react-flow__viewport');
  await expect(page.locator('.react-flow__node')).toHaveCount(4);
  const measure = () => viewport.evaluate(el => {
    const stage = el.closest('.react-flow')!.getBoundingClientRect();
    const nodes = Array.from(el.querySelectorAll('.react-flow__node'), n => n.getBoundingClientRect());
    const left = Math.min(...nodes.map(n => n.left)), right = Math.max(...nodes.map(n => n.right));
    const top = Math.min(...nodes.map(n => n.top)), bottom = Math.max(...nodes.map(n => n.bottom));
    return { dx: (left + right - stage.left - stage.right) / 2, dy: (top + bottom - stage.top - stage.bottom) / 2,
      zoom: new DOMMatrix(getComputedStyle(el).transform).a };
  });
  await expect.poll(async () => {
    const { dx, dy, zoom } = await measure();
    return Math.abs(dx) < 2 && Math.abs(dy) < 2 && zoom > 0.43 && zoom < 0.49;
  }).toBe(true);
  const stage = (await page.locator('.react-flow').boundingBox())!;
  await page.mouse.move(stage.x + stage.width / 2, stage.y + stage.height / 2);
  await page.keyboard.down('Control');
  await page.mouse.wheel(0, -180);
  await page.keyboard.up('Control');
  await expect.poll(async () => (await measure()).zoom).toBeGreaterThan(0.5);
  await page.setViewportSize({ width: 850, height: 900 });
  await expect.poll(async () => (await page.locator('.react-flow').boundingBox())!.width).toBeGreaterThan(stage.width);
  expect((await measure()).zoom).toBeGreaterThan(0.5);
});

test('duplicate names stay distinct through search, direct editing and keyboard connection', async ({ page, request }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  const { go, create, card } = await seed(page, request);
  const image = await create({ title: '站台', node_type: 'image', output: { active_version: 2 } });
  const video = await create({ title: '站台', node_type: 'video', status: 'idle', position_x: 630 });
  await go();
  await page.keyboard.press('ControlOrMeta+k');
  const search = page.getByPlaceholder('搜索节点标题、提示词或文本内容...');
  await search.fill('站台');
  const imageHit = page.getByRole('button', { name: /站台.*同名 1.*v2/ });
  await expect(imageHit).toBeVisible();
  await expect(page.getByRole('button', { name: /站台.*同名 2/ })).toBeVisible();
  await imageHit.click();
  await expect(search).toBeHidden();
  const node = card(image.id);
  await expect(node).toHaveClass(/\bselected\b/);
  const composer = page.locator('[data-node-composer]');
  await expect(composer).toContainText('直接编辑');
  await expect(composer).toContainText('站台（同名 1） · v2');
  const add = node.locator('[data-lumen-branch-btn=right][role=button]');
  async function start() {
    await add.press('Enter');
    const choose = page.getByRole('button', { name: '连接到已有节点' });
    await choose.press('Enter');
    await expect(page.getByRole('searchbox', { name: '搜索已有节点' })).toBeFocused();
  }
  await start();
  await page.keyboard.press('Escape');
  await expect(add).toBeFocused();
  await expect(page.locator('.react-flow__edge')).toHaveCount(0);
  await start();
  const first = page.getByRole('button', { name: /首帧 · 站台（同名 2）/ });
  const saved = page.waitForResponse(r => r.request().method() === 'POST' && r.url().endsWith('/edges'));
  await first.press('Enter');
  const response = await saved;
  expect(response.ok()).toBeTruthy();
  expect(response.request().postDataJSON()).toMatchObject({
    source_node_id: image.id, target_node_id: video.id, edge_meta: { slot: 'first_frame' },
  });
  const edge = page.locator('.react-flow__edge');
  await expect(edge).toHaveCount(1);
  await expect(card(video.id)).toBeAttached();
  await start();
  await expect(page.getByRole('dialog', { name: '连接到已有节点' })).toContainText('两节点之间已存在连线');
  await page.keyboard.press('Escape');
  await expect(add).toBeFocused();
  await page.keyboard.press('ControlOrMeta+z');
  await expect(edge).toHaveCount(0);
});

test('choosing an upstream node keeps the target and requested frame slot', async ({ page, request }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  const { go, create, card } = await seed(page, request);
  const image = await create({ title: '片尾', node_type: 'image' });
  const video = await create({ title: '短片', node_type: 'video', status: 'idle', position_x: 630 });
  await go();
  const node = card(video.id);
  await node.press('Enter');
  await node.locator('[data-lumen-branch-btn=left][role=button]').press('Enter');
  await page.getByRole('button', { name: '选择已有上游' }).press('Enter');
  const dialog = page.getByRole('dialog', { name: '选择上游节点' });
  await dialog.getByRole('searchbox').fill('片尾');
  const saved = page.waitForResponse(r => r.request().method() === 'POST' && r.url().endsWith('/edges'));
  await dialog.getByRole('button', { name: '尾帧 · 片尾' }).press('Enter');
  const response = await saved;
  expect(response.ok()).toBeTruthy();
  expect(response.request().postDataJSON()).toMatchObject({
    source_node_id: image.id, target_node_id: video.id, edge_meta: { slot: 'last_frame' },
  });
  await expect(dialog).toBeHidden();
  await expect(page.locator('.react-flow__edge')).toHaveCount(1);
});

test('a collapsed settings menu exposes only changed execution and network policies', async ({ page, request }) => {
  await page.setViewportSize({ width: 350, height: 850 });
  const { go } = await seed(page, request);
  await go();
  const toggle = page.locator('[data-agent-panel-toggle]');
  if (await toggle.getAttribute('aria-pressed') !== 'true') await toggle.click();
  const drawer = page.locator('#canvas-reception');
  const settings = drawer.getByRole('button', { name: '选项', exact: true });
  await expect(settings).toBeVisible();
  await expect(drawer.getByText('联网已开启')).toHaveCount(0);
  await settings.click();
  await drawer.getByRole('button', { name: '只写参数' }).click();
  await drawer.getByText('实时联网搜索').click();
  await settings.click();
  await expect(drawer.getByText('只写参数 · 联网已开启')).toBeVisible();
  const input = page.locator('[data-reception-input]');
  await expect(input).toHaveAccessibleName('给 Agent 的指令');
  await input.fill('站台');
  const send = drawer.getByRole('button', { name: '发送', exact: true });
  await expect(send).toBeInViewport();
});

test('a partial result previews version changes and only an explicit undo writes once', async ({ page, request }) => {
  await page.setViewportSize({ width: 1340, height: 920 });
  const { go, create, route, headers } = await seed(page, request);
  const first = await create({ node_type: 'image', title: '站台', output: { active_version: 3 } });
  const second = await create({ node_type: 'image', title: '站台', position_x: 550, output: { active_version: 1 } });
  const runtime = await (await request.get(route + '/runtime-snapshot', { headers })).json();
  const thread_id = runtime.threads[0].id;
  runtime.messages_by_thread[thread_id] = [{
    id: 'reply', thread_id, sender_role: 'assistant', content: '站台灯光已调整', created_at: new Date().toISOString(),
    metadata_json: { run_id: 'receipt', generation_outcomes: { completed: 2, failed: 1 },
      changeset_summary: { updated: 2, total: 2, changed_node_ids: [first.id, second.id],
        changed_node_versions: { [first.id]: 2, [second.id]: 1 } } },
  }];
  await page.route('**' + route + '/bootstrap*', async r => {
    const response = await r.fetch();
    await r.fulfill({ response, json: { ...await response.json(), runtime } });
  });
  await page.route('**' + route + '/runtime-snapshot*', r => r.fulfill({ json: runtime }));
  let writes = 0;
  await page.route('**' + route + '/runs/receipt/revert', async r => {
    writes++;
    const retained = [{ node_id: first.id, title: '站台', reason: '之后有手动编辑' }];
    await r.fulfill({ json: { run_id: 'receipt', reverted: 1, finished: true, skipped: retained,
      revert_summary: { restored: 1, skipped: 1, retained } } });
  });
  await go();
  const drawer = page.locator('#canvas-reception');
  await expect(drawer.getByText(/生成失败 1.*生成成功 2/).first()).toBeVisible();
  const undo = drawer.getByRole('button', { name: '撤销本轮 2 项' });
  await undo.click();
  const dialog = page.getByRole('dialog', { name: '撤销本轮 2 项' });
  await expect(dialog).toContainText('站台（同名 1） · v3');
  await expect(dialog).toContainText('本轮 v2 · 主版已变更');
  await expect(dialog).toContainText('站台（同名 2） · v1');
  await dialog.getByRole('button', { name: '取消', exact: true }).click();
  await expect(undo).toBeFocused();
  expect(writes).toBe(0);
  await undo.press('Enter');
  await dialog.getByRole('button', { name: '确认撤销' }).click();
  await drawer.getByText('部分撤销 · 已恢复 1 · 保留 1').click();
  await expect(drawer.getByText('站台（同名 1） · 之后有手动编辑')).toBeVisible();
  expect(writes).toBe(1);
  await expect(undo).toHaveCount(0);
});

test('context targets are independent of selection and locked destinations stay unavailable', async ({ page, request }) => {
  await page.setViewportSize({ width: 1440, height: 940 });
  const { go, create, card } = await seed(page, request);
  const first = await create({ title: '旁白文稿', output: { text: '已入夜' } });
  const locked = await create({ title: '原画保留', node_type: 'image', config: { locked: true }, position_x: 620 });
  await go();
  const source = card(first.id);
  await source.click({ position: { x: 16, y: 20 } });
  await expect(source).toHaveClass(/\bselected\b/);
  await card(locked.id).click({ button: 'right', position: { x: 16, y: 20 } });
  await expect(page.getByText('已锁定不可删')).toBeVisible();
  await expect(page.locator('.lumen-anim-popover-tl').filter({ hasText: '原画保留' })).toBeVisible();
  await page.keyboard.press('Escape');
  await expect(source).toHaveClass(/\bselected\b/);
  await expect(card(locked.id)).not.toHaveClass(/\bselected\b/);
  const add = source.locator('[data-lumen-branch-btn=right][role=button]');
  await add.press('Space');
  const connect = page.getByRole('button', { name: '连接到已有节点' });
  await expect(connect).toBeVisible();
  await page.keyboard.press('Escape');
  await expect(add).toBeFocused();
  await add.click();
  await connect.click();
  const dialog = page.getByRole('dialog', { name: '连接到已有节点' });
  await expect(dialog).toContainText('目标节点已锁定');
  await expect(dialog.getByRole('button', { name: /原画保留/ })).toHaveCount(0);
  await page.keyboard.press('Escape');
  await expect(page.locator('.react-flow__edge')).toHaveCount(0);
});

test('initial fit respects saved panel widths and an open custom layout', async ({ page, request }) => {
  await page.setViewportSize({ width: 1440, height: 940 });
  const { go, create } = await seed(page, request);
  await create({ title: '起点', position_x: -240 });
  await create({ title: '终点', position_x: 1120 });
  await page.addInitScript(() => {
    localStorage.setItem('lumen_panel_widths_v1', JSON.stringify({ sidebarWidth: 280, receptionWidth: 480 }));
  });
  await go();
  const stage = page.locator('.react-flow');
  await expect(stage.locator('.react-flow__node')).toHaveCount(2);
  await expect.poll(() => stage.evaluate(el => {
    const bounds = el.getBoundingClientRect();
    const nodes = Array.from(el.querySelectorAll('.react-flow__node'), n => n.getBoundingClientRect());
    const left = Math.min(...nodes.map(n => n.left)), right = Math.max(...nodes.map(n => n.right));
    return Math.abs(bounds.width - 680) <= 2 && Math.abs(left + right - bounds.left - bounds.right) < 4 &&
      Math.abs((right - left) / bounds.width - 1 / 1.28) < 0.01;
  })).toBe(true);
});

test('video multi-selection keeps every action and the downstream menu in the resized stage', async ({ page, request }) => {
  await page.setViewportSize({ width: 768, height: 844 });
  const { go, create, card } = await seed(page, request);
  const first = await create({ node_type: 'video', title: '白昼', output: { url: '/static/storage/sample.mp4' } });
  const second = await create({ title: '夜晚', position_x: 520 });
  await go();
  await card(first.id).press('Enter');
  await expect(card(first.id)).toHaveClass(/\bselected\b/);
  await card(second.id).click({ modifiers: ['ControlOrMeta'], position: { x: 25, y: 25 } });
  const toolbar = page.getByRole('group', { name: '选区操作' });
  const menu = toolbar.getByRole('button', { name: '汇总衍生', exact: true });
  for (const width of [768, 320, 390, 1360]) {
    await page.setViewportSize({ width, height: 844 });
    await expect(toolbar).toContainText('2 项');
    await expect.poll(() => toolbar.evaluate(el => {
      const stage = el.closest('[data-canvas-stage]')!.getBoundingClientRect();
      const buttons = [...el.querySelectorAll('button')];
      return buttons.length === 6 && buttons.every(b => {
        const rect = b.getBoundingClientRect();
        return rect.left >= stage.left && rect.right <= stage.right && rect.top >= stage.top &&
          rect.bottom <= stage.bottom && b.contains(document.elementFromPoint(
            rect.left + rect.width / 2, rect.top + rect.height / 2,
          ));
      });
    })).toBe(true);
    await menu.click();
    await toolbar.getByRole('button', { name: '汇总生文稿' }).click({ trial: true });
    await page.keyboard.press('Escape');
    await expect(menu).toHaveAttribute('aria-expanded', 'false');
  }
});
