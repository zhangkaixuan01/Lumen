import { test, expect, type Locator } from '@playwright/test';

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
