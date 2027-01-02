import { expect, test, type APIRequestContext, type Page } from '@playwright/test';
import { seed } from './seed';

async function firstLogin(page: Page, request: APIRequestContext, locale: string) {
  const { me } = await seed(page, request);
  await page.evaluate(({ user, locale }) => {
    localStorage.setItem('lumen_locale', locale);
    localStorage.setItem('lumen_auth_user', JSON.stringify({ ...user, must_change_password: true }));
  }, { user: me.user, locale });
  // Only the initial gate is simulated. Exercise the real change-password endpoint.
  await page.route('**/auth/me', route => route.fulfill({ json: { ...me.user, must_change_password: true } }));
  await page.setViewportSize({ width: 375, height: 375 });
  await page.reload();
  const modal = page.getByRole('dialog').filter({ has: page.locator('input[autocomplete="current-password"]') });
  const fields = modal.locator('input');
  const submit = modal.locator('button[type=submit]');
  await expect(fields.nth(0)).toBeFocused();
  return { modal, fields, submit };
}

for (const [locale, title] of [['zh-CN', '请先修改初始密码'], ['zh-TW', '請先變更初始密碼'], ['en', 'Change your initial password']]) {
  test('5B first login keeps focus, accepts Unicode and catches mismatches ' + locale, async ({ page, request }) => {
    const { modal, fields, submit } = await firstLogin(page, request, locale);
    await expect(modal).toHaveAccessibleName(title);
    await page.keyboard.press('Escape');
    await page.keyboard.press('Shift+Tab');
    await expect(submit).toBeFocused();
    await page.keyboard.press('Tab');
    await expect(fields.first()).toBeFocused();
    const next = '🌿'.repeat(128);
    await fields.nth(0).fill('incorrect');
    await fields.nth(1).fill(next + 'a');
    await fields.nth(2).fill('different');
    await submit.click();
    await expect(fields.nth(1)).toHaveAttribute('aria-invalid', 'true');
    await expect(fields.nth(1)).toBeFocused();
    await fields.nth(1).fill(next);
    await submit.click();
    await expect(fields.nth(2)).toBeFocused();
    await fields.nth(2).fill(next);
    await submit.click();
    await expect(fields.nth(0)).toHaveAttribute('aria-invalid', 'true');
    await expect(fields.nth(0)).toBeFocused();
    await fields.nth(0).fill('TestReviewFixture2026');
    await page.unroute('**/auth/me');
    await submit.click();
    await expect(modal).toHaveCount(0);
    await page.reload();
    await expect(page.getByRole('button', { name: 'Alpha', exact: true })).toBeVisible();
  });
}

test('5B an expired login revalidates before leaving the gate', async ({ page, request }) => {
  const { modal, fields, submit } = await firstLogin(page, request, 'en');
  await page.route('**/auth/change-password', route => route.fulfill({ status: 401, json: { detail: 'expired' } }));
  for (const expired of [false, true]) {
    if (expired) await page.route('**/auth/me', route => route.fulfill({ status: 401, json: { detail: 'expired' } }));
    await fields.nth(0).fill('current');
    await fields.nth(1).fill('next-password');
    await fields.nth(2).fill('next-password');
    const refresh = page.waitForResponse('**/auth/me');
    await submit.click();
    await refresh;
    if (!expired) {
      for (const input of await fields.all()) await expect(input).toHaveValue('');
      await expect(modal).toBeVisible();
    }
  }
  await expect(modal).toHaveCount(0);
  await expect.poll(() => page.evaluate(() => localStorage.getItem('lumen_access_token'))).toBeFalsy();
});

async function openProviderSettings(page: Page) {
  const more = page.getByRole('button', { name: '更多画布操作' });
  if (await more.isVisible()) await more.click();
  await page.getByRole('button', { name: 'Alpha', exact: true }).click();
  await page.getByRole('button', { name: '设置', exact: true }).first().click();
  const settings = page.getByRole('dialog', { name: '设置', exact: true });
  await settings.getByRole('tab', { name: '模型服务' }).click();
  return settings;
}

test('5B a malformed credential record cannot be treated as empty or auto-saved', async ({ page, request }) => {
  const { go } = await seed(page, request);
  await go();
  let damaged = true;
  let writes = 0;
  await page.route('**/settings/providers', async route => {
    if (route.request().method() === 'PUT') writes++;
    if (!damaged) return route.continue();
    return route.fulfill({
      status: 409,
      headers: { 'X-Lumen-Error-Code': 'provider_settings_unreadable' },
      json: { detail: 'cannot load' },
    });
  });
  const settings = await openProviderSettings(page);
  await expect(settings.getByText('模型配置无法读取，请联系管理员恢复原配置')).toBeVisible();
  const field = settings.locator('input[name="lumen_api_token_deepseek_api_key"]');
  await expect(field).toHaveCount(0);
  damaged = false;
  await settings.getByRole('button', { name: '重试', exact: true }).click();
  await expect(field).toBeVisible();
  await settings.getByRole('tab', { name: '偏好' }).click();
  await expect(settings.getByRole('tab', { name: '偏好' })).toHaveAttribute('aria-selected', 'true');
  expect(writes).toBe(0);
});

test('5B unreadable fields require explicit confirmation even on tab switch', async ({ page, request }) => {
  const { go } = await seed(page, request);
  const writes: Record<string, unknown>[] = [];
  await page.route('**/settings/providers', async route => {
    if (route.request().method() === 'PUT') {
      writes.push(route.request().postDataJSON());
      return route.fulfill({ status: 409, json: { detail: 'conflict' } });
    }
    const response = await route.fetch();
    const data = await response.json();
    data.fields.deepseek_api_key.unreadable = true;
    data.revision = 'test-snapshot';
    await route.fulfill({ json: data });
  });
  await go();
  const settings = await openProviderSettings(page);
  await expect(settings.getByText(/请先让管理员核对/)).toBeVisible();
  await settings.getByRole('button', { name: '清除 DeepSeek API Key', exact: true }).click();
  const confirm = settings.getByRole('checkbox', { name: /确认以下更改/ });
  await confirm.check();
  await settings.getByRole('button', { name: '撤销清除 DeepSeek API Key' }).click();
  const draft = settings.locator('input[name="lumen_api_token_deepseek_api_key"]');
  await draft.fill('replacement-fixture');
  await expect(confirm).not.toBeChecked();
  await settings.getByRole('tab', { name: '偏好' }).click();
  await expect(settings.getByText('请先确认要替换或清除的配置')).toBeVisible();
  expect(writes).toHaveLength(0);
  await confirm.check();
  await settings.getByRole('button', { name: '保存', exact: true }).click();
  await expect(settings.getByText(/配置已变更/)).toBeVisible();
  await expect(draft).toHaveValue('replacement-fixture');
  expect(writes).toEqual([{ expected_revision: 'test-snapshot', deepseek_api_key: 'replacement-fixture', confirm_unreadable: ['deepseek_api_key'] }]);
});
