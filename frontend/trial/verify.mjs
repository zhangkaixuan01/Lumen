// Disposable loopback trials only. Never use a real account, provider or existing installation.
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { existsSync, readFileSync, writeFileSync } from 'node:fs';
import { chromium, expect } from '@playwright/test';

const [port, record, peer] = process.argv.slice(2);
assert(/^[1-9]\d{3,4}$/.test(port) && Number(port) <= 65535 && record);
const initial = readFileSync(0, 'utf8').trim();
assert(/^[a-f0-9]{28,64}$/.test(initial), 'Expected a disposable test password on stdin');
const origin = 'http://127.0.0.1:' + port;
const digest = bytes => createHash('sha256').update(bytes).digest('hex');
const next = digest('change-' + initial);
const prior = existsSync(record) ? JSON.parse(readFileSync(record, 'utf8')) : null;
const browser = await chromium.launch({ channel: process.env.PLAYWRIGHT_CHANNEL || undefined });
try {
  const page = await browser.newPage({ locale: 'zh-CN', viewport: { width: 1440, height: 940 } });
  page.setDefaultTimeout(25000);
  const submissions = [];
  await page.route('**/*', async route => {
    const url = new URL(route.request().url());
    if (url.origin !== origin || (url.pathname.endsWith('/runs') && route.request().method() === 'POST')) {
      submissions.push(url.pathname);
      return route.abort();
    }
    await route.continue();
  });
  await page.goto(origin);
  await page.getByRole('button', { name: '登录', exact: true }).first().click();
  await page.getByPlaceholder('输入用户名').fill('admin');
  await page.getByPlaceholder('输入密码').fill(prior ? next : initial);
  await page.locator('form button[type="submit"]').last().click();
  if (!prior) {
    const dialog = page.getByRole('dialog', { name: '请先修改初始密码' });
    const fields = dialog.locator('input');
    await fields.nth(0).fill(initial);
    await fields.nth(1).fill(next);
    await fields.nth(2).fill(next);
    await dialog.locator('button[type=submit]').click();
    await expect(dialog).toBeHidden();
  }
  await page.getByRole('button', { name: '已有素材', exact: true }).waitFor();
  console.log('Login OK', port);
  const token = await page.evaluate(() => localStorage.getItem('lumen_access_token'));
  assert(token);
  const headers = { Authorization: 'Bearer ' + token };
  const request = page.request;
  const identity = await (await request.get(origin + '/api/v1/auth/me', { headers })).json();
  assert(identity.is_admin && !identity.must_change_password);
  // The invalid format is rejected immediately, without starting any transcription.
  const ws = await page.evaluate(async () => {
    const token = localStorage.getItem('lumen_access_token');
    const socket = new WebSocket('ws://' + location.host + '/api/v1/asr/stream?audio_format=trial&token=' + encodeURIComponent(token));
    return new Promise(resolve => {
      const timeout = setTimeout(() => resolve(false), 10000);
      socket.onmessage = event => {
        clearTimeout(timeout);
        resolve(JSON.parse(event.data).error?.includes('trial'));
        socket.close();
      };
      socket.onerror = () => resolve(false);
    });
  });
  assert(ws, 'WebSocket did not reach the ASR validation step');
  const cards = page.locator('.react-flow__node');
  if (!prior) {
    const fixture = await page.evaluate(() => {
      const canvas = document.createElement('canvas');
      canvas.width = 640;
      canvas.height = 360;
      const ctx = canvas.getContext('2d');
      ctx.fillStyle = 'hsl(' + Number(location.port) * 51 + ' 54% 56%)';
      ctx.fillRect(0, 0, 640, 360);
      ctx.fillStyle = '#fff';
      ctx.fillRect(85, 70, 200, 180);
      return canvas.toDataURL().split(',')[1];
    });
    await page.locator('input[type=file][accept="image/*,video/*,audio/*"]').first().setInputFiles({
      name: 'studio.png', mimeType: 'image/png', buffer: Buffer.from(fixture, 'base64'),
    });
    await page.getByRole('button', { name: '仅导入画布', exact: true }).click();
    await expect(cards).toHaveCount(1, { timeout: 30000 });
    await cards.first().click({ position: { x: 15, y: 15 } });
    await page.getByRole('button', { name: '裁剪', exact: true }).first().click();
    const dialog = page.getByRole('dialog').filter({ has: page.locator('[data-studio-toolbar]') });
    await dialog.getByRole('tab', { name: '调整像素', exact: true }).click();
    await dialog.getByLabel('宽度 (W)').fill('320');
    await dialog.getByRole('button', { name: '导出缩放副本' }).click();
    await expect(dialog).toBeHidden({ timeout: 30000 });
    await expect(cards).toHaveCount(2);
  } else {
    await page.goto(origin + '/?view=editor#canvas/' + prior.id);
  }
  await expect(cards).toHaveCount(2, { timeout: 30000 });
  const stream = page.waitForResponse(r => r.url().includes('/events') && r.status() === 200);
  await page.reload();
  await expect(cards).toHaveCount(2, { timeout: 30000 });
  assert((await stream).headers()['content-type'].includes('text/event-stream'));
  const id = new URL(page.url()).hash.split('/')[1];
  assert(id);
  const detail = await (await request.get(origin + '/api/v1/canvases/' + id, { headers })).json();
  assert.equal(detail.nodes.length, 2);
  assert.equal(detail.edges.length, 1);
  const media = [];
  for (const node of detail.nodes) {
    const url = new URL(node.output.url);
    assert.equal(url.origin, origin);
    const data = await request.get(url.href);
    assert(data.ok());
    const bytes = await data.body();
    media.push([url.pathname, digest(bytes), bytes.readUInt32BE(16), bytes.readUInt32BE(20)]);
  }
  media.sort((a,b) => a[2] - b[2]);
  assert.deepEqual(media.map(m => m.slice(2)), [[320,180],[640,360]]);
  const providers = origin + '/api/v1/settings/providers';
  if (!prior) {
    const saved = await request.put(providers, { headers, data: { minimax_api_key: digest('fixture-' + initial) } });
    assert(saved.ok());
  }
  const settings = await (await request.get(providers, { headers })).json();
  assert(settings.minimax_enabled && !settings.fields.minimax_api_key.unreadable);
  const current = { id, user: identity.id, title: detail.title, revision: settings.revision, media };
  if (prior) assert.deepEqual(current, prior);
  else writeFileSync(record, JSON.stringify(current), { mode: 0o600 });
  if (peer) {
    const other = JSON.parse(readFileSync(peer, 'utf8'));
    assert.notEqual(identity.id, other.user);
    assert.notEqual(id, other.id);
    assert.equal(detail.title, other.title);
    assert.notEqual(other.media[1][1], media[1][1]);
    for (const [file] of other.media) assert.equal((await request.get(origin + file)).status(), 404);
    assert.equal((await request.get(origin + '/api/v1/canvases/' + other.id, { headers })).status(), 404);
  }
  assert.deepEqual(submissions, []);
  console.log(prior ? 'Reopen OK' : 'Import and resize OK', port, 'SSE, WebSocket, media, settings', peer ? 'and isolation OK' : 'OK');
} finally {
  await browser.close();
}
