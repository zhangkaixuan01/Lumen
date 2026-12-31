import { test, expect, type Locator } from '@playwright/test';
import { seed } from './seed';

async function reachable(button: Locator) {
  await expect(button).toBeVisible();
  await expect.poll(() => button.evaluate((item) => {
    const rect = item.getBoundingClientRect();
    return rect.left >= 0 && rect.right <= window.innerWidth &&
      item.contains(document.elementFromPoint(rect.x + rect.width / 2, rect.y + rect.height / 2));
  })).toBe(true);
  await button.focus();
  await expect(button).toBeFocused();
}

for (const type of ['text', 'image', 'audio', 'video']) {
  test(`${type} selection has one outline and keeps the composer below the node at the stage edge`, async ({ page, request }) => {
    await page.setViewportSize({ width: 1440, height: 830 });
    const { create, card, go } = await seed(page, request);
    const { id } = await create({ node_type: type, title: type, status: 'idle' });
    await go();
    const node = card(id);
    // Keyboard selection during first fit must not strand a card outside the stage.
    await node.press('Enter');
    await expect.poll(() => node.evaluate(el => {
      const bounds = el.closest('.react-flow')!.getBoundingClientRect();
      const rect = el.getBoundingClientRect();
      return Math.abs((rect.top + rect.bottom - bounds.top - bounds.bottom) / 2);
    })).toBeLessThan(2);
    await expect(node).toHaveClass(/\bselected\b/);
    const face = node.locator('.lumen-node-card');
    await expect(face).toHaveCSS('outline-style', 'solid');
    await expect(face).toHaveCSS('outline-width', '2px');
    await expect(face).toHaveCSS('border-top-color', 'rgba(0, 0, 0, 0)');
    const composer = page.locator('[data-node-composer]');
    await expect(composer).toBeVisible();

    // Pan into the lower left, then resize to force a new viewport measurement.
    const stage = await page.locator('.react-flow').boundingBox();
    await page.mouse.move(stage!.x + 125, stage!.y + 120);
    await page.mouse.wheel(380, -320);
    await expect.poll(() => node.evaluate(el => el.getBoundingClientRect().bottom))
      .toBeGreaterThan(stage!.y + stage!.height - 120);
    await page.setViewportSize({ width: 1410, height: 795 });
    await expect.poll(() => composer.evaluate(el => {
      const stage = el.closest('.react-flow')!;
      const bounds = stage.getBoundingClientRect();
      const node = stage.querySelector('.react-flow__node.selected')!.getBoundingClientRect();
      const panel = el.getBoundingClientRect();
      return {
        centerError: Math.round(Math.abs(panel.left + panel.right - node.left - node.right) / 2),
        gap: Math.round(panel.top - node.bottom),
        overflows: panel.left < bounds.left && panel.bottom > bounds.bottom,
      };
    })).toEqual({ centerError: 0, gap: 14, overflows: true });
  });
}

test('canvas toolbars stay reachable with Agent open and search selects the result', async ({
  page, request,
}) => {
  const username = 'ui' + Date.now();
  const password = 'canvas-local-ui-test-only';
  const signup = await request.post('/api/v1/auth/register', {
    data: { username, nickname: '布局测试', password },
  });
  expect(signup.ok()).toBeTruthy();
  const { access_token: token } = await signup.json();
  const headers = { Authorization: 'Bearer ' + token };
  const { id } = await (await request.post('/api/v1/canvases', {
    headers, data: { title: '长画布标题 · 月面苗圃纸雕与釉彩分支的对照测试', space_type: 'personal' },
  })).json();
  const { id: nodeId } = await (await request.post('/api/v1/canvases/' + id + '/nodes', {
    headers,
    data: {
      title: '镜头卡', node_type: 'text', status: 'done', position_x: 100, position_y: 150,
      config: { prompt: '测试原稿' }, output: { text: '橙色邮筒' },
    },
  })).json();
  await page.setViewportSize({ width: 510, height: 714 });
  await page.goto('/#canvas/' + id);
  await page.getByPlaceholder('输入用户名').fill(username);
  await page.getByPlaceholder('输入密码').fill(password);
  await page.getByRole('button', { name: '登录', exact: true }).click();
  await expect(page.locator('.react-flow__node[data-id="' + nodeId + '"]')).toBeVisible();
  const agent = page.getByRole('button', { name: 'Agent 面板', exact: true });
  await expect(agent).toHaveAttribute('aria-pressed', 'true');

  for (const width of [510, 859, 1280, 1440]) {
    await page.setViewportSize({ width, height: 714 });
    const rename = page.locator('button[title$="（点击重命名画布）"]');
    await reachable(rename);
    await rename.click();
    const editor = page.locator('input:focus');
    await expect(editor).toHaveValue('长画布标题 · 月面苗圃纸雕与釉彩分支的对照测试');
    await editor.press('Escape');
    await reachable(agent);
    await reachable(page.getByTitle(/查看草稿与未引用节点/));
    for (const name of ['缩小画布', '放大画布', '适应画布']) {
      const button = page.getByRole('button', { name, exact: true });
      await reachable(button);
      await button.click();
    }
    const more = page.getByRole('button', { name: '更多视图操作' });
    if (await more.isVisible()) await more.click();
    await reachable(page.getByRole('button', { name: '小地图', exact: true }));
    if (await more.isVisible()) await more.click();
  }
  await page.setViewportSize({ width: 859, height: 714 });
  const moreCanvas = page.getByRole('button', { name: '更多画布操作' });
  if (await moreCanvas.isVisible()) await moreCanvas.click();
  const modifier = await page.evaluate(() => /Mac|iPhone|iPad/i.test(navigator.platform) ? '⌘' : 'Ctrl');
  await page.getByTitle(`搜索节点 (${modifier}+K)`).click();
  const search = page.getByPlaceholder('搜索节点标题、提示词或文本内容...');
  await search.fill('橙色邮筒');
  await search.press('Enter');
  await expect(page.locator('.react-flow__node.selected')).toHaveAttribute('data-id', nodeId);
});
