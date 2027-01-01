import { expect, test, type Locator } from '@playwright/test';
import { seed, testUsername } from './seed';

test('4F empty home offers one creation action and tells authors when an example will append', async ({ page, request }) => {
  const response = await request.post('/api/v1/auth/register', {
    data: { username: testUsername('home'), nickname: 'New', password: 'TestReviewFixture2026' },
  });
  expect(response.status()).toBe(201);
  await page.goto('/');
  await page.evaluate(({ access_token, user }) => {
    localStorage.setItem('lumen_access_token', access_token);
    localStorage.setItem('lumen_auth_user', JSON.stringify(user));
  }, await response.json());
  await page.reload();
  const create = page.getByRole('button', { name: '新建空白画布', exact: true });
  await expect(page.locator('.lm-home-recent-in').filter({ hasText: '新建空白画布' })).toBeVisible();
  await expect(create).toHaveCount(1);
  const input = page.locator('.lm-home-editor textarea');
  await input.fill('保留这句');
  await page.getByRole('button', { name: '追加图像示例' }).click();
  await expect(input).toHaveValue(/^保留这句\n画一座雨夜/);
  await input.fill('');
  await page.getByRole('button', { name: '图像', exact: true }).click();
  await page.getByRole('button', { name: '音频', exact: true }).click();
  await expect(input).toHaveValue(/^为雨夜/);
});

test('4F projects, same-title canvases and their menus are distinct in grid and list', async ({ page, request }) => {
  const { headers } = await seed(page, request);
  expect((await request.post('/api/v1/canvases', { headers, data: { title: 'Review' } })).ok()).toBeTruthy();
  expect((await request.post('/api/v1/folders', {
    headers, data: { name: 'Review', space_type: 'personal' },
  })).ok()).toBeTruthy();
  await page.goto('/?start#workspace');
  const button = (name: string) => page.getByRole('button', { name, exact: true });
  const names = ['项目 · Review', '画布 · Review（同名 1）', '画布 · Review（同名 2）'];
  for (const name of names) {
    await expect(button('打开' + name)).toBeVisible();
    await expect(button(name + ' 操作菜单')).toHaveAttribute('aria-expanded', 'false');
  }
  await button('批量选择').click();
  await button('全选').click();
  for (const name of ['网格视图', '列表视图']) {
    await page.getByRole('radio', { name }).click();
    for (const label of names) {
      await expect(page.getByRole('checkbox', { name: label, exact: true })).toBeChecked();
    }
    await expect(button('打开' + names[1])).toHaveCount(0);
  }
  await page.keyboard.press('Escape');
  await button('打开' + names[1]).press('Enter');
  await expect(page.locator('.react-flow')).toBeVisible();
});

test('4F search keeps one copy of each title plus the version and same-name index', async ({ page, request }) => {
  const { go, create } = await seed(page, request);
  const body = await page.screenshot();
  await page.route('**/gate.png', r => r.fulfill({ body, contentType: 'image/png' }));
  for (const x of [120, 600]) {
    await create({ node_type: 'image', title: '雾灯', position_x: x, output: { url: '/gate.png', active_version: 1 } });
  }
  await go();
  await page.keyboard.press('ControlOrMeta+k');
  const panel = page.getByRole('dialog', { name: '搜索画布节点' });
  await panel.getByRole('textbox').fill('雾灯');
  await panel.getByRole('button', { name: '图片', exact: true }).click();
  for (const index of [1, 2]) {
    await expect(panel.getByRole('button', { name: '雾灯 （同名 ' + index + '） v1 图片', exact: true })).toBeVisible();
  }
  await panel.getByRole('button', { name: /同名 2/ }).click();
  await expect(page.locator('.react-flow__node.selected')).toHaveCount(1);
});

for (const width of [350, 768]) {
  test('4F collapse and Escape restore focus at ' + width, async ({ page, request }) => {
    await page.setViewportSize({ width, height: 840 });
    const { go } = await seed(page, request);
    await go();
    const button = (name: string) => page.getByRole('button', { name, exact: true });
    const toggle = button('Agent 面板');
    if (await toggle.getAttribute('aria-pressed') === 'false') await toggle.click();
    await button('收起面板').press('Enter');
    await expect(toggle).toHaveAttribute('aria-pressed', 'false');
    await expect(toggle).toBeFocused();
    await toggle.click();
    const options = button('选项');
    await options.click();
    await button('只写参数').press('Escape');
    await expect(options).toHaveAttribute('aria-expanded', 'false');
    await expect(options).toBeFocused();
  });
}

async function reachable(button: Locator) {
  await expect(button).toBeInViewport({ ratio: 1 });
  await expect.poll(() => button.evaluate(el => {
    const r = el.getBoundingClientRect();
    return el.contains(document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2));
  })).toBe(true);
}

test('4F library close and style actions remain reachable with keyboard and pointer', async ({ page, request }) => {
  const { go } = await seed(page, request);
  for (const width of [320, 390, 768]) {
    await page.setViewportSize({ width, height: 720 });
    await go();
    const lib = page.getByRole('button', { name: '素材库', exact: true });
    await lib.press('Enter');
    const drawer = page.getByRole('region', { name: '素材库' });
    const close = drawer.getByRole('button', { name: '关闭素材库' });
    await expect(drawer.getByRole('tab', { name: '素材', exact: true })).toBeFocused();
    await page.keyboard.press('Tab');
    await expect(close).toBeFocused();
    await reachable(close);
    if (width < 640) {
      await expect(close).toHaveCSS('min-width', '44px');
      await expect(close).toHaveCSS('min-height', '44px');
    }
    await reachable(drawer.getByRole('button', { name: '上传', exact: true }));
    if (width === 320) {
      await drawer.getByRole('tab', { name: '风格' }).click();
      const refs = drawer.getByRole('button', { name: /^本轮参考 · .+/ });
      await expect(refs.nth(1)).toBeVisible();
      expect(await refs.first().getAttribute('aria-label')).not.toEqual(await refs.nth(1).getAttribute('aria-label'));
      await expect(drawer.getByRole('button', { name: /^设为基调 · .+/ }).first()).toBeVisible();
      await reachable(close);
      await refs.first().press('Escape');
    } else {
      await close.click();
    }
    await expect(drawer).toBeHidden();
    await expect(lib).toBeFocused();
  }
});

test('4F English presets with trailing spaces are still examples, not an authored draft', async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem('lumen_locale', 'en'));
  await page.goto('/');
  const button = (name: string) => page.getByRole('button', { name, exact: true });
  await button('More ideas').click();
  await button('Short Film').click();
  await expect(button('Short Film')).toHaveAttribute('aria-pressed', 'true');
  await button('Image').click();
  await expect(page.locator('.lm-home-editor textarea')).toHaveValue(/^Draw a station/);
});

test('4F Tab and Escape inside a library folder edit preserve keyboard navigation', async ({ page, request }) => {
  await page.setViewportSize({ width: 320, height: 720 });
  const { go } = await seed(page, request);
  await go();
  await page.getByRole('button', { name: '素材库', exact: true }).press('Enter');
  const drawer = page.getByRole('region', { name: '素材库' });
  const button = (name: string) => drawer.getByRole('button', { name, exact: true });
  const add = button('新目录');
  const input = drawer.getByRole('textbox', { name: '目录名' });
  await add.press('Enter');
  await input.fill('雾灯');
  await input.press('Tab');
  await expect(button('确认创建')).toBeFocused();
  await page.keyboard.press('Escape');
  await expect(add).toBeFocused();
  await expect(button('雾灯')).toHaveCount(0);
  await add.press('Enter');
  await input.fill('雾灯');
  await input.press('Tab');
  await page.keyboard.press('Enter');
  await expect(button('雾灯')).toBeVisible();
  await expect(add).toBeFocused();
  const search = drawer.getByPlaceholder('搜索标题或提示词');
  await search.fill('雾灯');
  await button('清空搜索').press('Enter');
  await expect(search).toHaveValue('');
  await expect(search).toBeFocused();
});
