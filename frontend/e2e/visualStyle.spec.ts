import { expect, test, type Locator } from '@playwright/test';
import { seed } from './seed';

test.beforeEach(({ baseURL }) => {
  if (!baseURL || !/^http:\/\/127\.0\.0\.1:\d+$/.test(baseURL) || process.env.APP_ENV !== 'test')
    throw Error('需要隔离测试环境');
});
test.use({ hasTouch: true, reducedMotion: 'reduce', viewport: { width: 390, height: 844 } });

async function touchTargets(items: Locator) {
  const boxes = await items.evaluateAll(nodes => nodes.map(node => {
    const r = node.getBoundingClientRect();
    return { width: r.width, height: r.height, left: r.left, right: r.right, top: r.top, bottom: r.bottom };
  }));
  expect(boxes.length).toBeGreaterThan(1);
  for (const [i, box] of boxes.entries()) {
    expect(Math.min(box.width, box.height)).toBeGreaterThanOrEqual(44);
    for (const other of boxes.slice(i + 1)) {
      expect(box.right <= other.left || other.right <= box.left ||
        box.bottom <= other.top || other.bottom <= box.top).toBe(true);
    }
  }
}

test('localized home keeps the three creation actions without the explanatory subtitle', async ({ page }) => {
  for (const [locale, heading, names] of [
    ['zh-CN', '让未知，自然浮现', ['图像', '音频', '视频']],
    ['zh-TW', '讓未知，自然浮現', ['圖像', '音訊', '影片']],
    ['en', 'Let the unseen surface', ['Image', 'Audio', 'Video']],
  ] as const) {
    await page.goto('/');
    await page.evaluate(value => localStorage.setItem('lumen_locale', value), locale);
    await page.reload();
    await expect(page.getByRole('heading', { name: heading, exact: true })).toBeVisible();
    await expect(page.getByRole('button', { name: /^(打开空白画布|開啟空白畫布|Open blank canvas)$/ })).toHaveCount(0);
    await expect(page.getByText(/和原生 AI Agent|Create images, audio and video with a native AI agent/)).toHaveCount(0);
    const options = page.locator('.lm-home-options');
    const starters = page.locator('.lm-home-starters');
    for (const width of [320, 390, 1024]) {
      await page.setViewportSize({ width, height: 766 });
      await touchTargets(options.locator('button:visible'));
      await touchTargets(starters.locator('button:visible'));
      for (const name of names) {
        const choice = starters.getByRole('button', { name, exact: true });
        await expect(choice).toBeVisible();
        await expect(choice).toBeInViewport({ ratio: 0.99 });
      }
      const model = options.locator('[aria-haspopup=listbox]').first();
      await model.click();
      const menu = page.getByRole('listbox').first();
      await expect(menu).toBeInViewport({ ratio: 0.99 });
      await model.click();
      expect(await options.evaluate(el => el.scrollWidth <= el.clientWidth + 1)).toBe(true);
    }
    await starters.getByRole('button', { name: names[1], exact: true }).click();
    await expect(starters.getByRole('button', { name: names[1], exact: true })).toHaveAttribute('aria-pressed', 'true');
    await expect(page.locator('.lm-home-editor textarea')).not.toHaveValue('');
  }
});

test('signed-in home keeps blank canvas creation beside recent canvases', async ({ page, request }) => {
  await page.setViewportSize({ width: 1280, height: 800 });
  await seed(page, request);
  await page.reload();
  const recent = page.locator('section').filter({ has: page.getByRole('heading', { name: '最近画布' }) });
  const create = recent.getByRole('button', { name: '新建空白画布', exact: true });
  await expect(create).toBeVisible();
  await expect(page.getByRole('button', { name: '打开空白画布', exact: true })).toHaveCount(0);
  await create.click();
  await expect(page.locator('.react-flow')).toBeVisible();
});

test('home respects motion changes and only fills an available example', async ({ page }) => {
  await page.setViewportSize({ width: 1200, height: 800 });
  await page.goto('/');
  const editor = page.locator('.lm-home-editor');
  const input = editor.getByRole('textbox');
  const caret = editor.locator('.lm-typewriter-caret');
  await expect(input).toBeVisible();
  await expect(caret).toHaveCount(0);
  await page.emulateMedia({ reducedMotion: 'no-preference' });
  await expect(caret).toBeVisible();
  await page.emulateMedia({ reducedMotion: 'reduce' });
  await expect(caret).toHaveCount(0);
  const example = editor.getByRole('button', { name: /填入示例/ });
  await example.click();
  await expect(input).toHaveValue(/雨夜/);
  await editor.getByRole('button', { name: '清空输入' }).click();
  await input.press('Tab');
  await expect(input).toHaveValue(/雨夜/);
});

test('home attachments keep Tab navigation and removal focus on touch screens', async ({ page }) => {
  await page.goto('/');
  const editor = page.locator('.lm-home-editor');
  const input = editor.getByRole('textbox');
  const image = { mimeType: 'image/png', buffer: await page.screenshot() };
  await page.locator('input[type=file][accept="image/*,video/*,audio/*"]').first()
    .setInputFiles([{ ...image, name: '封面.png' }, { ...image, name: '片尾.png' }]);
  await input.press('Tab');
  await expect(input).toHaveValue('');
  await expect(input).not.toBeFocused();
  const remove = editor.getByRole('button', { name: /^移除附件 / });
  await expect(remove).toHaveCount(2);
  for (const width of [320, 1024]) {
    await page.setViewportSize({ width, height: 800 });
    await touchTargets(remove);
    await expect(remove.first()).toHaveCSS('opacity', '1');
    expect(await editor.evaluate(el => el.scrollWidth <= el.clientWidth + 1)).toBe(true);
  }
  await remove.first().press('Enter');
  await expect(remove).toHaveAccessibleName('移除附件 片尾.png');
  await expect(remove).toBeFocused();
  await remove.press('Space');
  await expect(input).toBeFocused();
  await expect(input).toHaveValue('');
});

test('sign-in and registration keep the brand and input rules without a second product pitch', async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 720 });
  for (const [locale, headline, login, register, rule] of [
    ['zh-CN', '让未知，自然浮现', '登录 Lumen', '创建 Lumen 账号', '不少于 6 位字符'],
    ['zh-TW', '讓未知，自然浮現', '登入 Lumen', '建立 Lumen 帳號', '不少於 6 個字元'],
    ['en', 'Let the unseen surface', 'Sign in to Lumen', 'Create Lumen Account', 'At least 6 characters'],
  ] as const) {
    await page.goto('/');
    await page.evaluate(value => localStorage.setItem('lumen_locale', value), locale);
    for (const [route, title] of [['login', login], ['register', register]]) {
      await page.goto(`/?auth=${locale}-${route}#${route}`);
      await expect(page.getByRole('heading', { name: title, exact: true })).toBeVisible();
      const brand = page.locator('aside');
      await expect(brand.getByRole('heading', { name: headline })).toBeInViewport();
      await expect(brand.locator('p, li')).toHaveCount(0);
      await expect(page.locator('form input[autocomplete="username"]')).toBeVisible();
      if (route === 'register') await expect(page.getByPlaceholder(rule)).toBeVisible();
    }
  }
});

test('previewing authentication tabs stays one Tab stop and never switches the form', async ({ page }) => {
  await page.goto('/#login');
  const signIn = page.getByRole('tab', { name: '登录', exact: true });
  const register = page.getByRole('tab', { name: '注册', exact: true });
  await signIn.press('ArrowRight');
  await expect(register).toBeFocused();
  await expect(signIn).toHaveAttribute('aria-selected', 'true');
  await page.keyboard.press('Shift+Tab');
  await expect(page.getByRole('button', { name: '返回首页' })).toBeFocused();
  await page.keyboard.press('Tab');
  await expect(signIn).toBeFocused();
  await signIn.press('ArrowRight');
  await page.keyboard.press('Enter');
  await expect(register).toHaveAttribute('aria-selected', 'true');
  await register.press('ArrowLeft');
  await page.keyboard.press('Tab');
  await expect(page.getByPlaceholder('你的名字或称呼')).toBeFocused();
  await expect(page.getByRole('heading', { name: '创建 Lumen 账号' })).toBeVisible();
});

test('one setup action on an empty canvas opens the model service settings', async ({ page, request }) => {
  await page.setViewportSize({ width: 1440, height: 840 });
  const { go } = await seed(page, request);
  await go();
  const setup = page.getByRole('button', { name: '配置 DeepSeek API Key', exact: true });
  await expect(setup).toBeInViewport();
  await expect(page.getByText(/尚未配置 DeepSeek API Key/)).toHaveCount(0);
  await setup.click();
  const settings = page.getByRole('dialog', { name: '设置' });
  await expect(settings.getByRole('tab', { name: '模型服务', selected: true })).toBeVisible();
  await settings.getByRole('button', { name: '关闭设置' }).click();
  await expect(setup).toBeFocused();
});

test('both themes preserve contrast on opaque panels, selected options and primary actions', async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem('lumen_theme_mode_v2', 'system'));
  await page.goto('/');
  await page.locator('h1').waitFor();
  for (const colorScheme of ['light', 'dark'] as const) {
    await page.emulateMedia({ colorScheme });
    await expect(page.locator('html')).toHaveAttribute('data-theme', colorScheme);
    const ratios = await page.evaluate(() => {
      // Ask the browser to resolve minified hex, color functions and references.
      const tokens = getComputedStyle(document.documentElement);
      const swatch = document.createElement('canvas').getContext('2d')!;
      const luminance = (name: string) => {
        const color = tokens.getPropertyValue('--lm-' + name).trim();
        if (!CSS.supports('color', color)) throw Error('Invalid color token ' + name);
        swatch.clearRect(0, 0, 1, 1);
        swatch.fillStyle = color;
        swatch.fillRect(0, 0, 1, 1);
        const rgba = swatch.getImageData(0, 0, 1, 1).data;
        if (rgba[3] !== 255) throw Error('Expected opaque token ' + name);
        const [r, g, b] = [0, 1, 2].map(i => {
          const c = rgba[i] / 255;
          return c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
        });
        return 0.2126 * r + 0.7152 * g + 0.0722 * b;
      };
      const pairs = ['fg', 'fg-muted', 'fg-faint', 'accent', 'warn', 'danger', 'ok', 'info']
        .flatMap(text => ['bg-panel', 'bg-canvas', 'bg-control'].map(bg => [text, bg]));
      pairs.push(['accent', 'chosen'], ['cta-fg', 'cta'], ['cta-fg', 'cta-hover'], ['accent-fg', 'accent']);
      return pairs.map(([text, bg]) => {
        const a = luminance(text);
        const b = luminance(bg);
        return { text, bg, ratio: (Math.max(a, b) + .05) / (Math.min(a, b) + .05) };
      });
    });
    expect(ratios.filter(pair => pair.ratio < 4.5)).toEqual([]);
    await expect(page.locator('.lm-home-editor')).toHaveCSS('background-color', /^rgb\(/);
    await expect(page.locator('.lm-home-editor')).toHaveCSS('backdrop-filter', 'none');
  }
});

test('workspace view switch and canvas tools stay reachable by keyboard and touch', async ({ page, request }) => {
  const { go } = await seed(page, request);
  await page.goto('/?review#workspace');
  const views = page.getByRole('radiogroup', { name: '显示方式' }).getByRole('radio');
  await expect(views.first()).toBeChecked();
  await touchTargets(views);
  await views.first().press('ArrowRight');
  await expect(views.last()).toBeChecked();
  await expect(page.getByText('Review', { exact: true }).first()).toBeVisible();
  await views.last().press('Home');
  await expect(views.first()).toBeChecked();
  await go();
  const rail = page.locator('.lumen-creation-tools');
  await touchTargets(rail.locator('button:visible'));
  for (const [width, height] of [[320, 650], [390, 844], [844, 390]]) {
    await page.setViewportSize({ width, height });
    for (const name of ['添加评论', '选择工具']) {
      const button = rail.getByRole('button', { name, exact: true });
      await button.click();
      await expect(button).toBeInViewport({ ratio: 0.95 });
      await expect(button).toHaveAttribute('aria-pressed', 'true');
    }
  }
});

test('double text on a 320px screen leaves navigation, profile and settings actions usable', async ({ page, request }) => {
  await page.setViewportSize({ width: 320, height: 650 });
  await page.goto('/');
  await page.locator('h1').waitFor();
  const doubleText = async () => {
    const size = await page.evaluate(() => parseFloat(getComputedStyle(document.documentElement).fontSize));
    await page.addStyleTag({ content: 'html { font-size: ' + size * 2 + 'px !important; }' });
  };
  await doubleText();
  const nav = page.locator('.lm-top-nav');
  await touchTargets(nav.getByRole('button'));
  for (const label of ['首页', '工作空间', '登录']) {
    await nav.getByRole('button', { name: label, exact: true }).click({ trial: true });
  }
  const home = page.locator('.lm-home-editor');
  expect(await home.evaluate(el => el.scrollWidth <= el.clientWidth + 1)).toBe(true);
  const { go } = await seed(page, request);
  await go();
  const more = page.getByRole('button', { name: '更多画布操作' });
  if (await more.isVisible()) await more.click();
  await page.getByRole('button', { name: 'Alpha', exact: true }).click();
  await page.getByRole('button', { name: '设置', exact: true }).first().click();
  const dialog = page.getByRole('dialog', { name: '设置' });
  await expect(dialog).toBeVisible();
  await doubleText();
  for (const name of ['更换头像', '取消', '关闭设置']) {
    await dialog.getByRole('button', { name, exact: true }).last().click({ trial: true });
  }
  for (const el of [dialog.getByRole('tabpanel'), dialog.locator('footer')]) {
    expect(await el.evaluate(e => e.scrollWidth <= e.clientWidth + 1)).toBe(true);
  }
  const tabs = dialog.getByRole('tab');
  await tabs.first().press('End');
  await expect(tabs.last()).toBeFocused();
  await expect(tabs.last()).toBeInViewport({ ratio: 0.95 });
});
