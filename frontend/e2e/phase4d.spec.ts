import { execFileSync } from 'node:child_process';
import { writeFileSync } from 'node:fs';
import { expect, test, type Page } from '@playwright/test';
import { seed } from './seed';

test.beforeEach(async ({ baseURL }) => {
  if (!baseURL || !/^http:\/\/127\.0\.0\.1:\d+$/.test(baseURL) || process.env.APP_ENV !== 'test')
    throw Error('需要隔离测试环境');
});
test.use({ viewport: { width: 1440, height: 900 } });

function fixture(file: string) {
  const ffmpeg = execFileSync('.venv/bin/python', ['-c', 'import imageio_ffmpeg; print(imageio_ffmpeg.get_ffmpeg_exe())'],
    { cwd: '../backend', encoding: 'utf8' }).trim();
  execFileSync(ffmpeg, ['-v', 'error', '-f', 'lavfi', '-i',
    'color=c=teal:s=640x360:d=4:r=25,drawbox=x=40:y=300:w=560:h=18:color=black:t=fill',
    ...(file.endsWith('.png') ? ['-frames:v', '1'] : ['-c:v', 'libx264', '-pix_fmt', 'yuv420p']), file]);
  return ffmpeg;
}

async function openFile(page: Page, setup: Awaited<ReturnType<typeof seed>>, file: string) {
  const { go, card, route } = setup;
  await go();
  const saved = page.waitForResponse(r => r.request().method() === 'POST' && r.url().endsWith(route + '/nodes'));
  await page.locator('[data-creation-rail] input[type=file]').setInputFiles(file);
  const uploaded = await (await saved).json();
  await card(uploaded.id).click({ position: { x: 15, y: 15 } });
  await page.getByRole('button', { name: file.endsWith('.png') ? '裁剪' : '修剪并转码为副本', exact: true }).first().click();
  const dialog = page.getByRole('dialog').filter({ has: page.locator('[data-studio-toolbar]') });
  await expect(dialog.locator('[data-studio-toolbar]')).toContainText('v1');
  return { uploaded, dialog };
}

test('4D same-source masks stay isolated and the resized copy survives tool and layout switches', async ({ page, request }, info) => {
  const setup = await seed(page, request);
  const file = info.outputPath('atelier.png');
  fixture(file);
  const { dialog, uploaded } = await openFile(page, setup, file);
  const tab = (name: string) => dialog.getByRole('tab', { name, exact: true }).click();
  await tab('标注');
  const mask = dialog.locator('canvas').last();
  const painted = () => mask.evaluate((el: HTMLCanvasElement) => {
    const ctx = el.getContext('2d')!;
    return ctx.getImageData(el.width / 2, el.height / 2, 1, 1).data[3];
  });
  await mask.click();
  await expect.poll(painted).toBeGreaterThan(0);
  // Restoring an inactive tool keeps one undo step. Consuming that step does
  // not imply that the canvas is blank when there were multiple strokes.
  await mask.click({ position: { x: 24, y: 24 } });
  await tab('擦除');
  expect(await painted()).toBe(0);
  await tab('标注');
  await dialog.getByRole('button', { name: /撤销/ }).click();
  expect(await painted()).toBeGreaterThan(0);
  await tab('裁剪');
  await tab('标注');
  expect(await painted()).toBeGreaterThan(0);
  await dialog.getByRole('button', { name: /清空/ }).click();
  expect(await painted()).toBe(0);
  await mask.click();
  await tab('擦除');
  expect(await painted()).toBe(0);
  await tab('调整像素');
  const width = dialog.getByLabel('宽度 (W)');
  await width.fill('8192');
  await expect(dialog.getByRole('button', { name: '导出缩放副本' })).toBeDisabled();
  await expect(dialog.getByRole('alert')).toContainText('4096');
  await width.fill('320');
  await tab('扩图');
  await expect(dialog.getByRole('button', { name: /生成扩图/ })).toBeDisabled();
  await page.setViewportSize({ width: 390, height: 650 });
  await dialog.getByRole('button', { name: /全部工具/ }).click();
  const tools = page.getByRole('dialog', { name: '全部工具' });
  await tools.getByRole('button', { name: '标注', exact: true }).click();
  await expect.poll(painted).toBeGreaterThan(0);
  await dialog.getByRole('button', { name: /撤销/ }).click();
  expect(await painted()).toBe(0);
  await dialog.getByRole('button', { name: /全部工具/ }).click();
  await tools.getByRole('button', { name: '调整像素', exact: true }).click();
  await expect(width).toHaveValue('320');
  await expect(dialog.getByLabel('高度 (H)')).toHaveValue('180');
  await dialog.getByRole('button', { name: '导出缩放副本' }).click();
  await expect(dialog).toBeHidden();
  const detail = await (await request.get(setup.route, { headers: setup.headers })).json();
  const copy = detail.nodes.find((n: { id: string }) => n.id !== uploaded.id);
  expect(detail.nodes).toHaveLength(2);
  expect(detail.edges).toEqual([expect.objectContaining({ source_node_id: uploaded.id, target_node_id: copy.id })]);
  const image = await request.get(copy.output.url, { headers: setup.headers });
  expect(image.headers()['content-type']).toContain('image/png');
  const bytes = await image.body();
  expect([bytes.readUInt32BE(16), bytes.readUInt32BE(20)]).toEqual([320, 180]);
});

test('4D compares real frames, offsets SRT to the trim, and exports the chosen position only once', async ({ page, request }, info) => {
  const setup = await seed(page, request);
  const cap = await setup.create({ title: '对白', output: { text: '1\n00:00:01,000 --> 00:00:02,600\nQuiet station' } });
  await setup.create({ title: '对白', position_y: 560, output: { text: 'Earlier' } });
  const file = info.outputPath('film.mp4');
  const ffmpeg = fixture(file);
  const { dialog, uploaded } = await openFile(page, setup, file);
  const track = dialog.getByLabel('画布字幕');
  await expect(track.locator('option').nth(1)).toContainText('同名');
  await expect(track.locator('option').nth(1)).not.toContainText('[字幕]');
  const start = dialog.getByLabel('入点秒', { exact: true });
  await start.fill('1.2');
  await start.press('Escape');
  await expect(dialog).toBeVisible();
  await expect(start).toHaveValue('0');
  await start.fill('0.4');
  await start.press('Enter');
  const end = dialog.getByLabel('出点秒', { exact: true });
  await end.fill('2.4');
  await end.press('Enter');
  const proof = () => page.waitForResponse(r => r.url().endsWith('/video-clip') && r.request().postDataJSON()?.preview_only);
  const first = proof();
  await track.selectOption(cap.id);
  const response = await first;
  expect(response.status()).toBe(200);
  expect(response.headers()['cache-control']).toBe('no-store');
  expect(response.headers()['content-type']).toBe('image/png');
  expect(Number(response.headers()['x-frame-seconds'])).toBeGreaterThanOrEqual(1);
  const burn = dialog.getByAltText('同帧字幕叠加');
  await expect(burn).toHaveJSProperty('naturalWidth', 1280);
  const original = await burn.getAttribute('src');
  await dialog.getByRole('button', { name: '原片', exact: true }).click();
  await expect(dialog.getByAltText('同帧原片')).toHaveAttribute('src', original!);
  const top = proof();
  await dialog.getByRole('button', { name: '顶部', exact: true }).click();
  expect((await top).status()).toBe(200);
  await expect(burn).toHaveJSProperty('naturalWidth', 1280);
  expect(await burn.getAttribute('src')).not.toBe(original);
  await track.selectOption('');
  await expect(burn).toHaveCount(0);
  await expect(dialog.getByText('原片已有的文字会保留。')).toHaveCount(0);
  const again = proof();
  await track.selectOption(cap.id);
  expect((await again).status()).toBe(200);
  const read = async () => (await request.get(setup.route, { headers: setup.headers })).json();
  expect((await read()).nodes).toHaveLength(3);
  const result = page.waitForResponse(r => r.url().endsWith('/video-clip') && !r.request().postDataJSON().preview_only);
  await dialog.getByRole('button', { name: '导出带字幕的修剪副本' }).click();
  const clip = await result;
  expect(clip.request().postDataJSON()).toMatchObject({ start_sec: .4, end_sec: 2.4, subtitle_position: 'top',
    expected_source: { active_version: 1 }, subtitle_node_id: cap.id });
  expect(clip.status()).toBe(200);
  await expect(dialog).toBeHidden();
  const { nodes, edges } = await read();
  expect(nodes).toHaveLength(4);
  const item = (await clip.json()).items[0];
  expect(new Set(edges.filter((e: { target_node_id: string }) => e.target_node_id === item.node_id)
    .map((e: { source_node_id: string }) => e.source_node_id)))
    .toEqual(new Set([cap.id, uploaded.id]));
  const output = await request.get(item.url, { headers: setup.headers });
  expect(output.headers()['content-type']).toContain('video/mp4');
  const saved = info.outputPath('copy.mp4');
  writeFileSync(saved, await output.body());
  const decoded = execFileSync(ffmpeg, ['-v', 'error', '-i', saved, '-pix_fmt', 'gray', '-f', 'rawvideo', '-'],
    { maxBuffer: 20_000_000 });
  const frame = 640 * 360;
  expect(decoded.length / frame).toBe(50);
  const hasWhite = (n: number, half: number) =>
    decoded.subarray((n + half / 2) * frame, (n + half / 2 + .5) * frame).some(x => x > 200);
  expect([hasWhite(0, 0), hasWhite(30, 0), hasWhite(30, 1)]).toEqual([false, true, false]);
});

test('4D a failed canvas refresh retries just the local read without resubmitting the render', async ({ page, request }) => {
  const { go, create, me, route } = await seed(page, request);
  const body = await page.screenshot();
  await page.route('**/dawn.png', r => r.fulfill({ body, contentType: 'image/png' }));
  await create({ node_type: 'image', title: '清晨', output: { url: '/dawn.png', width: 1440, height: 900 } });
  let count = 0;
  let project = '';
  let failRead = false;
  await page.route('**/timeline-render', async r => {
    count++;
    const payload = r.request().postDataJSON();
    const saved = await create({ node_type: 'video', title: payload.title, position_x: 580,
      config: { timeline_spec: { ...payload.timeline_spec, revision: 1 } } });
    project = saved.id;
    await r.fulfill({ json: { job_id: 'delivery', status: 'queued' } });
  });
  await page.route('**/render-jobs/delivery', async r => {
    failRead = true;
    await r.fulfill({ json: { job_id: 'delivery', kind: 'render', quality: 'final', save_mode: 'new_node',
      status: 'done', progress: 100, error: null, user_id: me.user.id, canvas_id: route.split('/').at(-1),
      result: { node_id: project, revision: 1, url: '/cut.mp4' } } });
  });
  await page.route('**' + route, r => failRead && r.request().method() === 'GET'
    ? r.fulfill({ status: 503, json: { detail: '同步失败' } }) : r.continue());
  await go();
  await page.getByTitle(/分镜剪辑台 · 多轨/).click();
  const editor = page.getByRole('dialog', { name: /Timeline Studio/ });
  await editor.getByRole('button', { name: '导出成片 MP4', exact: true }).first().click();
  const retry = editor.getByRole('button', { name: '重新同步成片' });
  await expect(retry).toBeVisible();
  await expect(editor.getByText('成片已保存，当前画布待刷新。')).toBeVisible();
  failRead = false;
  await retry.click();
  await expect(retry).toHaveCount(0);
  await expect(editor.getByRole('button', { name: '画布定位' })).toBeVisible();
  expect(count).toBe(1);
});

test('4D full screen copies every Markdown paragraph and commits composed text only once', async ({ page, request, context }) => {
  const { go, create, card, route, headers } = await seed(page, request);
  await context.grantPermissions(['clipboard-read', 'clipboard-write'], { origin: new URL(page.url()).origin });
  const paragraphs = Array.from({ length: 46 }, (_, i) => '雨站第' + (i + 1) + '段');
  const text = paragraphs.join('\n\n');
  const { id } = await create({ title: '雨站', output: { text, active_version: 1, versions: [{ version: 1, text }] } });
  await go();
  await card(id).getByText(paragraphs[0], { exact: true }).first().dblclick();
  const editor = page.locator('[contenteditable="true"]:visible').last();
  await expect(editor).toContainText(paragraphs.at(-1)!);
  await editor.evaluate(el => window.getSelection()!.selectAllChildren(el.querySelector('p')!));
  const dialog = page.getByRole('dialog').filter({ has: page.getByRole('button', { name: /返回画布/ }) });
  await dialog.getByRole('button', { name: '复制全文' }).click();
  await expect(dialog.getByRole('button', { name: /已复制/ })).toBeVisible();
  expect(await page.evaluate(async expected => (await navigator.clipboard.readText()).trim() === expected, text)).toBe(true);
  expect(await page.evaluate(() => window.getSelection()?.toString().trim())).toBe(paragraphs[0]);
  const updates: string[] = [];
  page.on('request', req => {
    if (req.method() === 'PATCH' && req.url().endsWith('/nodes/' + id) && req.postDataJSON()?.output?.text)
      updates.push(req.postDataJSON().output.text);
  });
  await editor.focus();
  await editor.evaluate(el => window.getSelection()!.collapse(el.querySelector('p')!.firstChild!, 0));
  await editor.dispatchEvent('compositionstart');
  await page.keyboard.insertText('序幕');
  await editor.dispatchEvent('compositionend', { data: '序幕' });
  await dialog.getByRole('button', { name: /返回画布/ }).click();
  await expect(dialog).toBeHidden();
  await expect.poll(async () => {
    const data = await (await request.get(route, { headers })).json();
    return data.nodes.find((n: { id: string }) => n.id === id)?.output.text.trim();
  }).toBe('序幕' + text);
  expect(updates.map(value => value.trim())).toEqual(['序幕' + text]);
});
