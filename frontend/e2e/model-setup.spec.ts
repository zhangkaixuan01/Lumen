import { test, expect } from '@playwright/test';
import { seed } from './seed';

test('guest sign-in returns to the original home draft after dismissing setup', async ({ page, request }) => {
  const username = 'guest' + Date.now();
  const password = 'LocalFixtureOnly2026';
  expect((await request.post('/api/v1/auth/register', {
    data: { username, nickname: '草稿', password },
  })).ok()).toBeTruthy();
  const requests: string[] = [];
  page.on('request', r => {
    if (r.method() === 'POST' && /\/(runs|canvases)$/.test(r.url())) requests.push(r.url());
  });
  await page.goto('/');
  const draft = page.locator('[data-home-prompt]');
  await draft.fill('保留原稿');
  await draft.press('Enter');
  await page.getByPlaceholder('输入用户名').fill(username);
  await page.getByPlaceholder('输入密码').fill(password);
  await page.getByRole('button', { name: /登录并/ }).click();
  const settings = page.getByRole('dialog', { name: '设置' });
  await expect(settings.locator('input[name^=lumen_api_token_]')).toHaveCount(1);
  await settings.getByRole('button', { name: '稍后配置，返回创作' }).click();
  await expect(draft).toBeFocused();
  await expect(draft).toHaveValue('保留原稿');
  expect(requests).toEqual([]);
});

const samples = [
  ['video', 'volcengine:doubao-seedance-2-5-260628', 'volcengine_ark_api_key'],
  ['audio', 'volcengine:seed-audio-1.0', 'volcengine_speech_api_key'],
  ['audio', 'volcengine:doubao-seed-audio-1-5-261128', 'volcengine_ark_api_key'],
  ['image', 'dashscope:qwen-image-3.0-pro', 'dashscope_api_key'],
  ['video', 'dashscope:happywan', 'dashscope_api_key'],
  ['video', 'kling:kling-v3', 'kling_api_key'],
  ['audio', 'minimax:speech-2.8-hd', 'minimax_api_key'],
];

for (const [node_type, model, field] of samples) {
  test('only configure the service for ' + model, async ({ page, request }) => {
    const { go, create, card } = await seed(page, request);
    const target = await create({ node_type, title: '样本', status: 'idle',
      config: { prompt: '保留提示词', model, params: node_type === 'video' ? { audio: false } : {} } });
    const calls: string[] = [];
    page.on('request', r => {
      if (/execute-direct|\/runs$|balance|check-models/.test(r.url())) calls.push(r.url());
    });
    await go();
    await card(target.id).click();
    const input = page.locator('[data-node-composer] textarea').first();
    await expect(input).toHaveValue('保留提示词');
    if (model.includes('seedance')) await expect(page.locator('[data-node-composer]')).toContainText('无声');
    await input.press('Enter');
    const settings = page.getByRole('dialog', { name: '设置' });
    const fields = settings.locator('input[name^=lumen_api_token_]');
    await expect(settings.locator('input[name=lumen_api_token_' + field + ']')).toBeVisible();
    await expect(fields).toHaveCount(1);
    await expect(settings.locator('input[name=lumen_dashscope_endpoint]')).toHaveCount(model.endsWith('happywan') ? 1 : 0);
    if (model.includes('seedance')) {
      await fields.fill('fixture');
      await settings.getByRole('button', { name: '保存', exact: true }).click();
      await expect(fields).toHaveValue('');
    }
    await settings.getByRole('button', { name: '稍后配置，返回创作' }).click();
    await expect(input).toBeFocused();
    await expect(input).toHaveValue('保留提示词');
    expect(calls).toEqual([]);
  });
}

test('a checked image does not enable an unchecked Agent and editing invalidates evidence', async ({ page, request }) => {
  const { go } = await seed(page, request);
  await go();
  await page.getByRole('button', { name: '配置 DeepSeek API Key', exact: true }).click();
  const settings = page.getByRole('dialog', { name: '设置' });
  await expect(settings.locator('input[name^=lumen_api_token_]')).toHaveCount(1);
  await settings.getByRole('button', { name: '查看其他可选服务' }).click();
  const key = settings.locator('input[name=lumen_api_token_volcengine_ark_api_key]');
  await key.fill('local-fixture');
  await page.route('**/settings/providers/volcengine/check-models', r => r.fulfill({ json: {
    checked_at: '2027-01-02T12:00:00Z', models: [
      { model_id: 'doubao-seedream-5-5-261028', label: 'Image sample', status: 'available', category: 'image' },
      { model_id: 'doubao-seed-evolving', label: 'Agent sample', status: 'not_activated', category: 'llm' },
    ],
  }}));
  await settings.getByRole('button', { name: '检测模型开通' }).click();
  await expect(settings.getByText('请求已检查', { exact: true })).toHaveCount(1);
  await expect(settings.getByText(/已开通可用|可用火山主脑|检测通过/)).toHaveCount(0);
  await expect(settings.getByText('Agent sample')).toBeVisible();
  await key.fill('changed-fixture');
  await expect(settings.getByText('Agent sample')).toHaveCount(0);
});
