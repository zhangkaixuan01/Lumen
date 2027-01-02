import { execFileSync } from 'node:child_process';
import { expect, test, type Locator, type Page } from '@playwright/test';
import { seed } from './seed';

test.beforeEach(({ baseURL }) => {
  if (!baseURL || !/^http:\/\/127\.0\.0\.1:\d+$/.test(baseURL) || process.env.APP_ENV !== 'test')
    throw Error('需要隔离测试环境');
});
test.use({ viewport: { width: 1440, height: 900 } });
test.setTimeout(30_000);

async function checkCycle(page: Page, dialog: Locator) {
  await expect(dialog).toBeVisible();
  await expect(dialog.locator(':focus')).toHaveCount(1);
  for (const key of ['Shift+Tab', 'Tab']) {
    const start = await dialog.locator(':focus').elementHandle();
    let rounds = 0;
    for (let i = 0; rounds < 2 && i < 160; i++) {
      await page.keyboard.press(key);
      const result = await dialog.evaluate((el, first) => {
        if (!el.contains(document.activeElement)) return 'outside';
        return first === document.activeElement ? 'loop' : 'inside';
      }, start);
      expect(result).not.toBe('outside');
      if (result === 'loop') rounds++;
    }
    expect(rounds).toBe(2);
  }
}

test('settings contains focus, previews tabs without saving and restores the opener', async ({ page, request }) => {
  const { go } = await seed(page, request);
  await go();
  const more = page.getByRole('button', { name: '更多画布操作' });
  if (await more.isVisible()) await more.click();
  const account = page.getByRole('button', { name: 'Alpha', exact: true });
  await account.click();
  await page.getByRole('button', { name: '设置', exact: true }).first().click();
  const dialog = page.getByRole('dialog', { name: '设置' });
  await checkCycle(page, dialog);
  const logout = dialog.getByRole('button', { name: '退出登录' });
  await logout.click();
  const confirmation = page.getByRole('dialog', { name: '退出登录' });
  await checkCycle(page, confirmation);
  await page.evaluate(() => document.dispatchEvent(new KeyboardEvent('keydown', {
    key: 'Escape', bubbles: true, isComposing: true,
  })));
  await expect(confirmation).toBeVisible();
  await page.keyboard.press('Escape');
  await expect(confirmation).toBeHidden();
  await expect(logout).toBeFocused();
  const tabs = dialog.getByRole('tablist').first().getByRole('tab');
  await tabs.first().focus();
  await page.keyboard.press('End');
  await expect(tabs.last()).toBeFocused();
  await expect(tabs.first()).toHaveAttribute('aria-selected', 'true');
  await page.keyboard.press('ArrowRight');
  await expect(tabs.first()).toBeFocused();
  await page.keyboard.press('ArrowRight');
  await page.keyboard.press('Enter');
  await expect(tabs.nth(1)).toHaveAttribute('aria-selected', 'true');
  await expect(dialog.getByRole('tabpanel').first()).toHaveAttribute('aria-labelledby', (await tabs.nth(1).getAttribute('id'))!);
  await page.keyboard.press('Escape');
  await expect(dialog).toBeHidden();
  await expect(account).toBeFocused();
});

test('closing search immediately returns shortcuts to the canvas during the fade', async ({ page, request }) => {
  await page.emulateMedia({ reducedMotion: 'no-preference' });
  const { go, create } = await seed(page, request);
  await create({ title: '搜索焦点' });
  await go();
  const stage = page.locator('[data-canvas-stage]');
  const search = page.getByRole('dialog', { name: '搜索画布节点' });
  await stage.focus();
  await page.keyboard.press('ControlOrMeta+k');
  await expect(search.getByRole('textbox')).toBeFocused();
  await expect(search).toHaveAttribute('aria-modal', 'true');
  await page.keyboard.press('Escape');
  await page.keyboard.press('ControlOrMeta+k');
  await expect(search.getByRole('textbox')).toBeFocused();
  await page.keyboard.press('Escape');
  await expect(stage).toBeFocused();
});

test('rail modes report state and a persistent hand survives Space', async ({ page, request }) => {
  const { go } = await seed(page, request);
  await go();
  const rail = page.locator('[data-creation-rail]');
  const stage = page.locator('[data-canvas-stage]');
  const hand = rail.getByRole('button', { name: '抓手平移' });
  await stage.focus();
  await page.keyboard.down('Space');
  await expect(hand).toHaveAttribute('aria-pressed', 'true');
  await page.keyboard.up('Space');
  await expect(hand).toHaveAttribute('aria-pressed', 'false');
  await hand.press('Space');
  await expect(hand).toHaveAttribute('aria-pressed', 'true');
  for (const name of ['选择工具', '框选批注', '添加评论', '抓手平移']) {
    const button = rail.getByRole('button', { name, exact: true });
    await button.click();
    await expect(button).toHaveAttribute('aria-pressed', 'true');
    await expect(rail.locator('[aria-pressed=true]')).toHaveCount(1);
  }
  await stage.focus();
  await page.keyboard.press('Space');
  await expect(hand).toHaveAttribute('aria-pressed', 'true');
  await stage.press('c');
  await expect(rail.getByRole('button', { name: '添加评论' })).toHaveAttribute('aria-pressed', 'true');
  await expect(hand).toHaveAttribute('aria-pressed', 'false');
  await hand.click();
  await page.emulateMedia({ forcedColors: 'active' });
  await expect(hand).toHaveCSS('border-top-style', 'solid');
  await expect(hand).toHaveCSS('border-top-width', '2px');
});

test('clearing a recovered guest draft keeps new unsent text out of tab recovery', async ({ page }) => {
  await page.goto('/');
  const input = page.locator('form textarea').first();
  await input.fill('带入登录的草稿');
  await input.press('Enter');
  await expect(page.getByPlaceholder('输入用户名')).toBeVisible();
  await page.goBack();
  await expect(input).toHaveValue('带入登录的草稿');
  await page.getByRole('button', { name: '清空输入', exact: true }).click();
  await input.fill('这段不需要恢复');
  await expect(page.getByText('已恢复草稿，尚未发送')).toHaveCount(0);
  await page.reload();
  await expect(input).toHaveValue('');
});

test('guest reload during authentication needs explicit review and keeps the text', async ({ page, request }) => {
  const username = 'guest' + Date.now();
  const password = 'LocalFixtureOnly2026';
  expect((await request.post('/api/v1/auth/register', {
    data: { username, nickname: '草稿', password },
  })).ok()).toBeTruthy();
  const actions: string[] = [];
  page.on('request', r => {
    if (r.method() === 'POST' && /\/(runs|canvases)$/.test(r.url())) actions.push(r.url());
  });
  await page.goto('/');
  const draft = page.locator('form textarea').first();
  const text = '保留画面的留白';
  await draft.fill(text);
  await draft.press('Enter');
  await expect(page.getByPlaceholder('输入用户名')).toBeVisible();
  await page.reload();
  await expect(page.getByText(text, { exact: true })).toBeVisible();
  await page.getByPlaceholder('输入用户名').fill(username);
  await page.getByPlaceholder('输入密码').fill(password);
  await page.getByRole('button', { name: '登录并恢复草稿' }).click();
  await expect(draft).toHaveValue(text);
  expect(actions).toEqual([]);
});

test('export without audio keeps the original and stores a separate trackless copy', async ({ page, request }, info) => {
  const { go, route, headers } = await seed(page, request);
  await go();
  const file = info.outputPath('tone.mp4');
  const ffmpeg = execFileSync('.venv/bin/python', ['-c', 'import imageio_ffmpeg; print(imageio_ffmpeg.get_ffmpeg_exe())'],
    { cwd: '../backend', encoding: 'utf8' }).trim();
  execFileSync(ffmpeg, ['-v', 'error', '-f', 'lavfi', '-i', 'color=c=blue:s=320x180:d=2', '-f', 'lavfi',
    '-i', 'sine=frequency=330:duration=2', '-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-c:a', 'aac', file]);
  const writes: string[] = [];
  page.on('request', r => {
    if (/execute-direct|\/runs$|\/video-clip$/.test(r.url())) writes.push(r.url());
  });
  const saved = page.waitForResponse(r => r.request().method() === 'POST' && r.url().endsWith(route + '/nodes'));
  await page.locator('[data-creation-rail] input[type=file]').setInputFiles(file);
  const source = await (await saved).json();
  await page.locator('.react-flow__node').first().click({ position: { x: 15, y: 15 } });
  await page.getByRole('button', { name: '修剪并转码为副本', exact: true }).first().click();
  const exported = page.waitForResponse(r => r.url().endsWith('/video-clip'));
  await page.getByRole('button', { name: '导出无音轨副本' }).click();
  const res = await exported;
  expect(res.ok()).toBeTruthy();
  expect(res.request().postDataJSON()).toMatchObject({ mode: 'trim', remove_audio: true, save_to_canvas: true });
  await expect(page.locator('.react-flow__node')).toHaveCount(2);
  await page.reload();
  await expect(page.locator('.react-flow__node')).toHaveCount(2);
  const { nodes } = await (await request.get(route, { headers })).json();
  const original = nodes.find((n: any) => n.id === source.id);
  const copy = nodes.find((n: any) => n.id !== source.id);
  expect(original.output).toMatchObject({ url: source.output.url, has_audio: true });
  expect(copy.output).toMatchObject({ origin_node_id: source.id, has_audio: false });
  expect(copy.output.url).not.toBe(original.output.url);
  expect(writes).toHaveLength(1);
});

for (const [extension, action] of [['wav', '音频剪辑与淡入淡出'], ['mp4', '修剪并转码为副本'], ['png', '裁剪']]) {
  test(extension + ' studio stays accessible at limited height', async ({ page, request }, info) => {
    const { go, route } = await seed(page, request);
    await go();
    if (extension === 'wav') {
      await page.evaluate(() => localStorage.setItem('lumen_theme_mode_v2', 'system'));
      await page.reload();
      await expect(page.locator('[data-creation-rail]')).toBeVisible();
    }
    const file = info.outputPath('studio.' + extension);
    const ffmpeg = execFileSync('.venv/bin/python', ['-c', 'import imageio_ffmpeg; print(imageio_ffmpeg.get_ffmpeg_exe())'],
      { cwd: '../backend', encoding: 'utf8' }).trim();
    execFileSync(ffmpeg, ['-v', 'error', '-f', 'lavfi', '-i', ...(extension === 'wav'
      ? ['anoisesrc=d=3:r=24000:seed=11', '-c:a', 'pcm_s16le']
      : ['color=c=blue:s=320x180:d=2', ...(extension === 'png' ? ['-frames:v', '1'] : ['-c:v', 'libx264', '-pix_fmt', 'yuv420p'])]), file]);
    const saved = page.waitForResponse(r => r.request().method() === 'POST' && r.url().endsWith(route + '/nodes'));
    await page.locator('[data-creation-rail] input[type=file]').setInputFiles(file);
    expect((await saved).ok()).toBeTruthy();
    await page.locator('.react-flow__node').first().click({position: { x: 15, y: 15 }});
    await page.getByRole('button', { name: action, exact: true }).first().click();
    const dialog = page.getByRole('dialog').last();
    await page.setViewportSize({ width: 1024, height: 560 });
    await checkCycle(page, dialog);
    if (extension === 'wav') {
      const note = dialog.getByText(/选段仅含变速/);
      const listen = dialog.getByRole('button', { name: '试听成品' });
      await page.route('**/audio-clip', r => r.fulfill({ status: 400, json: { detail: '本次试听无法完成' } }), { times: 1 });
      await listen.click();
      await expect(dialog.getByRole('alert')).toContainText('本次试听无法完成');
      await listen.click();
      await expect(dialog.getByLabel('成品试听结果')).toBeVisible();
      for (const colorScheme of ['light', 'dark'] as const) {
        await page.emulateMedia({ colorScheme });
        await expect(page.locator('html')).toHaveAttribute('data-theme', colorScheme);
        for (const [width, height] of [[320, 650], [390, 650], [390, 844], [768, 620], [844, 390], [1024, 560], [1440, 900]]) {
          await page.setViewportSize({ width, height });
          await note.evaluate(el => el.scrollIntoView({ block: 'center' }));
          await expect(note).toHaveCSS('color', 'rgb(184, 190, 205)');
          expect(await note.evaluate(el => {
            const lines = document.createRange();
            lines.selectNodeContents(el);
            return Array.from(lines.getClientRects()).every(r =>
              el.contains(document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2)));
          }), String([colorScheme, width, height])).toBe(true);
        }
      }
      await page.setViewportSize({ width: 320, height: 650 });
      await note.evaluate(el => {
        el.style.fontSize = '24px';
        el.scrollIntoView({ block: 'center' });
      });
      await expect(note).toBeInViewport({ ratio: 1 });
      await page.setViewportSize({ width: 1024, height: 560 });
      const radio = dialog.getByRole('radiogroup', { name: '输出格式' }).getByRole('radio');
      await radio.first().press('End');
      await expect(radio.last()).toBeChecked();
      await radio.last().press('Home');
      await expect(radio.first()).toBeChecked();
    }
    await page.setViewportSize({ width: 320, height: 650 });
    const header = dialog.locator('[data-studio-toolbar]');
    await expect(header).toBeVisible();
    await expect(header.locator('button').last()).toBeInViewport({ ratio: 1 });
    const tabs = header.getByRole('tab');
    const count = extension === 'png' ? 10 : extension === 'mp4' ? 5 : 2;
    const first = extension === 'wav' ? tabs.first() : header.getByRole('button', { name: /全部工具/ });
    await expect(first).toBeInViewport({ ratio: 0.95 });
    expect((await first.boundingBox())!.height).toBeGreaterThanOrEqual(44);
    await expect(dialog.locator('.lm-studio-layout')).toHaveCSS('backdrop-filter', 'none');
    expect(await header.evaluate(el => {
      const title = el.querySelector('span.truncate')!;
      return title.clientWidth > 0 && title.clientWidth === title.scrollWidth && el.clientWidth >= el.scrollWidth;
    })).toBe(true);
    if (extension !== 'wav') {
      await expect(tabs).toHaveCount(0);
      await first.click();
      const chooser = page.getByRole('dialog', { name: '全部工具' });
      const items = chooser.locator('button[aria-pressed]');
      await expect(items).toHaveCount(count);
      await expect(items.first()).toHaveAttribute('aria-pressed', 'true');
      await expect(items.first()).toBeFocused();
      expect((await items.first().boundingBox())!.height).toBeGreaterThanOrEqual(44);
      await page.keyboard.press('End');
      await expect(items.last()).toBeFocused();
      await page.keyboard.press('Escape');
      await expect(chooser).toBeHidden();
      await expect(first).toBeFocused();
      await first.click();
      await items.last().click();
      await expect(chooser).toBeHidden();
      await expect(first).toBeFocused();
      await first.click();
      await expect(items.first()).toHaveAttribute('aria-pressed', 'true');
      await page.keyboard.press('Escape');
    }
    await page.setViewportSize({ width: 1440, height: 900 });
    await expect(tabs).toHaveCount(count);
    await tabs.first().focus();
    await page.keyboard.press('End');
    await expect(tabs.last()).toBeFocused();
    await expect(tabs.last()).toBeInViewport({ ratio: 0.95 });
    await expect(dialog.getByRole('tabpanel').first()).toBeVisible();
    await page.keyboard.press('Escape');
    await expect(dialog).toBeHidden();
  });
}

test('late Agent startup preserves keyboard focus on a panel splitter', async ({ page, request }) => {
  const { go } = await seed(page, request);
  const drawer = Promise.withResolvers<void>();
  await page.route('**/MainChatDrawer-*.js*', async route => {
    await drawer.promise;
    await route.continue();
  }, { times: 1 });
  const sidebar = page.getByRole('separator', { name: '侧边栏宽度' });
  try {
    await go();
    await sidebar.press('ArrowRight');
    await expect(sidebar).toBeFocused();
  } finally {
    drawer.resolve();
  }
  const width = Number(await sidebar.getAttribute('aria-valuenow'));
  await expect(page.locator('[data-reception-input]')).toBeVisible();
  await page.evaluate(() => new Promise<void>(resolve => {
    requestAnimationFrame(() => requestAnimationFrame(() => resolve()));
  }));
  await expect(sidebar).toBeFocused();
  await page.keyboard.press('Shift+ArrowRight');
  await expect(sidebar).toHaveAttribute('aria-valuenow', String(width + 32));
});

test('both splitters support keyboard, click, drag, fold and reset', async ({ page, request }) => {
  const { go } = await seed(page, request);
  await go();
  for (const left of [true, false]) {
    const split = page.getByRole('separator', { name: left ? '侧边栏宽度' : 'Agent 面板宽度' });
    const toggle = page.locator(left ? '[data-sidebar-toggle]' : '[data-agent-panel-toggle]');
    if (!(await split.isVisible())) await toggle.click();
    await expect(split).toBeVisible();
    await split.press('Enter');
    const read = async () => Number(await split.getAttribute('aria-valuenow'));
    const initial = await read();
    const direction = left ? 'ArrowRight' : 'ArrowLeft';
    await split.press(direction);
    expect(await read()).toBe(initial + 8);
    await split.press('Shift+' + direction);
    expect(await read()).toBe(initial + 40);
    await split.press('Home');
    expect(await read()).toBe(Number(await split.getAttribute('aria-valuemin')));
    await split.press('End');
    expect(await read()).toBe(Number(await split.getAttribute('aria-valuemax')));
    await split.click();
    await page.getByRole('button', { name: /默认 · \d+ px/ }).click();
    await expect(split).toBeFocused();
    expect(await read()).toBe(initial);
    await split.hover();
    const rect = (await split.boundingBox())!;
    await page.mouse.down();
    await page.mouse.move(rect.x + rect.width / 2 + (left ? 23 : -23), rect.y + 20, { steps: 4 });
    await page.mouse.up();
    expect(await read()).toBe(initial + 23);
    await split.dblclick();
    expect(await read()).toBe(initial);
    await split.press('Space');
    await page.getByRole('button', { name: '收起', exact: true }).click();
    await expect(split).toBeHidden();
    await toggle.click();
    await expect(split).toBeVisible();
  }
});

test('changing layout during a splitter drag clears the pending fold', async ({ page, request }) => {
  const { go } = await seed(page, request);
  await go();
  const split = page.getByRole('separator', { name: 'Agent 面板宽度' });
  const panel = page.locator('#canvas-reception aside').first();
  await expect(panel).toHaveCSS('opacity', '1');
  const rect = (await split.boundingBox())!;
  await page.mouse.move(rect.x + rect.width / 2, 140);
  await page.mouse.down();
  await page.mouse.move(1250, 140, { steps: 4 });
  await expect(panel).toHaveCSS('opacity', '0.45');
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(split).toHaveCount(0);
  await page.mouse.up();
  await expect(panel).toHaveCSS('opacity', '1');
  await page.setViewportSize({ width: 1440, height: 900 });
  await expect(split).toBeVisible();
  await expect(panel).toHaveCSS('opacity', '1');
});

test('read-only review entry remains clickable beside real canvas comments', async ({ page, request }) => {
  const { headers, newUser } = await seed(page, request);
  const peer = await newUser('Peer');
  const post = async (route: string, data: Record<string, unknown>) => {
    const r = await request.post('/api/v1/' + route, { headers, data });
    expect(r.ok()).toBeTruthy();
    return r.json();
  };
  const team = await post('teams', { name: '评审' });
  await post('teams/' + team.id + '/members', { identifier: peer.user.username });
  const canvas = await post('canvases', { title: '图像审阅', team_id: team.id, space_type: 'team' });
  await post('canvases/' + canvas.id + '/comments', { text: '这里需要留出片名的位置', x: 10, y: 20 });
  await page.evaluate(({ access_token, user }) => {
    localStorage.setItem('lumen_access_token', access_token);
    localStorage.setItem('lumen_auth_user', JSON.stringify(user));
  }, peer);
  await page.goto('/?peer#canvas/' + canvas.id);
  const button = page.getByRole('button', { name: '查看与批注' });
  const pin = page.getByRole('button', { name: /这里需要留出片名的位置/ });
  await expect(pin).toBeVisible();
  const checkEntry = async () => {
    await expect.poll(() => button.evaluate(el => {
      const r = el.getBoundingClientRect();
      return [.05, .25, .5, .75, .95].every(f => el.contains(document.elementFromPoint(r.x + r.width * f, r.y + r.height / 2)));
    })).toBeTruthy();
    await button.click({ trial: true });
  };
  for (const width of [1280, 1440, 1024, 768, 390, 320, 1280]) {
    await page.setViewportSize({ width, height: 720 });
    await checkEntry();
  }
  await page.context().setOffline(true);
  try {
    await checkEntry();
  } finally {
    await page.context().setOffline(false);
  }
  await expect(pin).toBeVisible();
  await checkEntry();
  await page.setViewportSize({ width: 844, height: 390 });
  await page.getByRole('button', { name: '批注 · 1', exact: true }).click();
  await expect(page.getByPlaceholder(/只读审阅模式/)).toBeVisible();
  await page.keyboard.press('Escape');
  await page.setViewportSize({ width: 1440, height: 800 });
  await pin.press('Enter');
  await expect(pin).toHaveAttribute('aria-expanded', 'true');
  await button.click();
  await expect(page.getByPlaceholder(/只读审阅模式/)).toBeVisible();
});

test('approval checkboxes name their targets, keep choices by id, submit only selected work', async ({ page, request }) => {
  const { go, create, route, headers } = await seed(page, request);
  const modalities = ['image', 'audio', 'video'];
  await page.route('**/settings/providers', route => route.fulfill({ json: {
    fields: {}, deepseek_enabled: true, ark_enabled: true, speech_enabled: false,
  }}));
  const targets: string[] = [];
  for (const node_type of modalities) {
    targets.push((await create({ node_type, title: '作品 ' + node_type, output: { active_version: 2 } })).id);
  }
  const snapshot = await (await request.get(route + '/runtime-snapshot', { headers })).json();
  const thread_id = snapshot.threads[0].id;
  const titles = ['站台配色', '环境声', '雨夜短片'];
  const run = {
    id: 'run-review', thread_id, goal: '雨夜站台', status: 'waiting_approval', summary: '已生成方案',
    pending_task_ids: ['a', 'b', 'c'], pending_titles: titles, cost: { spent_cny: 0, budget_cny: 3, has_unpriced: true },
  };
  const tasks = modalities.map((modality, i) => ({
    id: run.pending_task_ids[i], run_id: run.id, thread_id, target_node_id: targets[i],
    title: titles[i], assigned_agent: modality, agent_name: 'Agent', status: 'pending',
    progress: 0, awaiting_approval: true, modality, estimated_cny: [0.28, 0.00042, undefined][i],
    model_spec: ['volcengine:seedream-5.5', 'volcengine:seed-tts-2.0', 'volcengine:seedance-2.0'][i],
    params: [{ ratio: '1:1', size: '2K' }, {}, { ratio: '16:9' }][i],
  }));
  const runtime = { ...snapshot, active_runs: [run], latest_run: run, active_run: run, tasks };
  runtime.messages_by_thread[thread_id] = ['user', 'assistant'].map((sender_role, i) => ({
    id: 'message' + i, sender_role, thread_id, created_at: new Date(Date.now() - 1000 + i * 100).toISOString(),
    content: i ? '已拟定三项任务' : '雨夜站台', metadata_json: { run_id: run.id },
  }));
  await page.route('**' + route + '/bootstrap*', async r => {
    const response = await r.fetch();
    await r.fulfill({ response, json: { ...await response.json(), runtime } });
  });
  await page.route('**' + route + '/runtime-snapshot*', r => r.fulfill({ json: runtime }));
  const calls: { approved_task_ids: string[] }[] = [];
  await page.route('**/runs/run-review/approve', async r => {
    calls.push(r.request().postDataJSON());
    await r.fulfill({ json: { status: 'queued', run_id: run.id, approved_task_ids: ['a'] } });
  });
  await go();
  const boxes = titles.map(t => page.getByRole('checkbox', { name: new RegExp(t) }));
  for (const box of boxes) await expect(box).toHaveCount(1);
  await expect(boxes[0]).toHaveAccessibleDescription(/1:1.*¥/);
  const approval = page.locator('[data-approval-banner]').filter({ has: boxes[0] });
  await expect(approval).toHaveCSS('backdrop-filter', 'none');
  const target = approval.getByRole('button', { name: /定位 站台配色.*作品 image.*v2/ });
  await expect(target).toContainText('作品 image');
  await expect(target).toContainText('v2');
  const checkedBeforeFocus = await boxes[0].isChecked();
  await target.click();
  expect(await boxes[0].isChecked()).toBe(checkedBeforeFocus);
  expect(calls).toEqual([]);
  const summary = approval.locator('summary');
  const budget = approval.getByText('本轮预算 ¥3.00', { exact: true });
  await expect(budget).not.toBeVisible();
  await expect(approval.getByText('另有未定价调用')).toBeVisible();
  await summary.press('Enter');
  await expect(budget).toBeVisible();
  await summary.press('Space');
  await expect(budget).not.toBeVisible();
  const input = page.locator('[data-reception-input]');
  const warning = page.getByText('发送新指令将取消待确认的生成', { exact: true });
  await expect(warning).toBeVisible();
  await expect(input).toHaveAccessibleDescription(/发送新指令将取消待确认的生成/);
  await input.fill('调整色调');
  await expect(input).toHaveAccessibleDescription(/发送新指令将取消待确认的生成/);
  await expect(warning).toBeVisible();
  await input.clear();
  for (const box of boxes) {
    if (await box.isChecked()) await box.press('Space');
    await expect(box).not.toBeChecked();
  }
  await boxes[0].press('Space');
  await expect(boxes[0]).toBeChecked();
  await expect(boxes[1]).not.toBeChecked();
  await expect(boxes[2]).not.toBeChecked();
  const skippedPrice = approval.getByText('约 ¥0.0004', { exact: true });
  await expect(skippedPrice).toBeVisible();
  await expect(skippedPrice).toHaveCSS('text-decoration-line', 'none');
  await expect(approval.getByText('本次所选预计 ¥0.28')).toBeVisible();
  await expect(approval.getByText(/所选执行后预计剩余/)).toHaveCount(0);
  for (const [width, height] of [[320, 650], [390, 844], [1440, 900]]) {
    await page.setViewportSize({ width, height });
    await approval.getByRole('button', { name: /批准所选/ }).click({ trial: true });
    expect(await approval.evaluate(el => el.scrollWidth <= el.clientWidth + 1)).toBe(true);
    await expect(boxes[0]).toBeChecked();
  }
  await page.setViewportSize({ width: 320, height: 650 });
  const enlarged = await page.addStyleTag({ content: 'html { font-size: 162.5% !important; }' });
  await expect(warning).toBeInViewport({ ratio: 0.99 });
  expect(await warning.evaluate(el => el.clientHeight >= el.scrollHeight && el.clientWidth >= el.scrollWidth)).toBe(true);
  await enlarged.evaluate(el => (el as HTMLStyleElement).remove());
  await page.getByRole('button', { name: '收起 Agent · 返回画布' }).click();
  const floating = page.locator('[data-bottom-composer-stack]');
  const approve = floating.getByRole('button', { name: /批准可用/ });
  await expect(floating.getByRole('checkbox', { name: /站台配色/ })).toBeChecked();
  await approve.click({ trial: true });
  await expect(approve).toBeInViewport({ ratio: 0.99 });
  expect(await floating.locator('.lm-approval').evaluate(el => el.scrollWidth <= el.clientWidth + 1)).toBe(true);
  await floating.getByRole('button', { name: '在 Agent 中查看' }).click();
  await expect(boxes[0]).toBeChecked();
  expect(calls).toHaveLength(0);
  await page.setViewportSize({ width: 1440, height: 900 });
  tasks.reverse();
  await page.reload();
  await expect(boxes[0]).toBeChecked();
  await expect(boxes[1]).not.toBeChecked();
  await expect(boxes[2]).not.toBeChecked();
  await page.getByRole('button', { name: /批准所选/ }).click();
  await expect.poll(() => calls.length).toBe(1);
  expect(calls[0].approved_task_ids).toEqual(['a']);
});

test('canvas honors independent live changes of motion, contrast and transparency', async ({ page, request }) => {
  const { go, create } = await seed(page, request);
  await create({ title: '长镜头', output: { text: '夜景' } });
  await go();
  const cdp = await page.context().newCDPSession(page);
  const emulate = (names: string[]) => cdp.send('Emulation.setEmulatedMedia', {
    features: names.map(name => ({ name, value: name === 'prefers-contrast' ? 'more' : 'reduce' })),
  });
  const rail = page.locator('.lumen-creation-tools');
  const blur = () => rail.evaluate(e => getComputedStyle(e).backdropFilter);
  const changes = (name: string) => page.getByRole('button', { name, exact: true }).evaluate(async button => {
    const viewport = document.querySelector('.react-flow__viewport')!;
    const frames = new Set([getComputedStyle(viewport).transform]);
    (button as HTMLButtonElement).click();
    const end = performance.now() + 380;
    do {
      await new Promise(requestAnimationFrame);
      frames.add(getComputedStyle(viewport).transform);
    } while (performance.now() < end);
    return frames.size;
  });
  await expect.poll(blur).toContain('blur');
  await emulate(['prefers-reduced-motion']);
  expect(await changes('缩小画布')).toBe(2);
  await expect.poll(blur).toContain('blur');
  for (const names of [['prefers-reduced-transparency'], ['prefers-contrast'],
    ['prefers-reduced-motion', 'prefers-reduced-transparency']]) {
    await emulate(names);
    await expect.poll(blur).toBe('none');
    await expect(rail).toHaveCSS('background-color', /^rgb\(/);
  }
  expect(await changes('适应画布')).toBe(2);
  await emulate([]);
  await expect.poll(blur).toContain('blur');
  expect(await changes('缩小画布')).toBeGreaterThan(2);
});

test('guest import survives back, refresh and reattachment without starting a run', async ({ page, request }) => {
  const username = 'import' + Date.now();
  const password = 'LocalFixtureOnly2026';
  expect((await request.post('/api/v1/auth/register', {
    data: { username, nickname: '导入', password },
  })).ok()).toBeTruthy();
  const runs: string[] = [];
  page.on('request', r => { if (r.method() === 'POST' && r.url().endsWith('/runs')) runs.push(r.url()); });
  await page.goto('/');
  const file = { name: '作品.png', mimeType: 'image/png', buffer: await page.screenshot() };
  const addFile = () => page.locator('input[type=file][accept="image/*,video/*,audio/*"]').first().setInputFiles(file);
  const submit = page.getByRole('button', { name: '仅导入画布', exact: true });
  const draft = page.locator('form textarea').first();
  await draft.fill('先看素材');
  await addFile();
  await submit.click();
  const signIn = page.getByRole('button', { name: '登录并导入' });
  await expect(signIn).toBeVisible();
  await page.goBack();
  await expect(draft).toHaveValue('先看素材');
  await submit.click();
  await expect(signIn).toBeVisible();
  await page.reload();
  await expect(page.getByText(/需重新添加.*作品.png/)).toBeVisible();
  await page.getByPlaceholder('输入用户名').fill(username);
  await page.getByPlaceholder('输入密码').fill(password);
  await page.getByRole('button', { name: '登录并恢复草稿' }).click();
  await expect(draft).toHaveValue('先看素材');
  await expect(page.getByRole('alert').filter({ hasText: /作品.png/ })).toBeVisible();
  await expect(page.getByText('仅导入画布，不发送指令')).toBeVisible();
  await draft.press('Enter');
  await expect(draft).toHaveValue('先看素材');
  await addFile();
  await expect(page.getByRole('alert').filter({ hasText: /作品.png/ })).toHaveCount(0);
  await submit.click();
  await expect(page.locator('.react-flow__node')).toHaveCount(1);
  expect(runs).toEqual([]);
  expect(await page.evaluate(() => Object.keys(sessionStorage).some(k => k.endsWith(':guest-home')))).toBe(false);
});

for (const width of [390, 1440]) {
  test.describe('attachments ' + width, () => {
    test.use({ hasTouch: true, viewport: { width, height: 850 } });
    test('visible, named removals retain free text and focus', async ({ page, request }) => {
      const { go, create, card } = await seed(page, request);
      const image = await page.screenshot({ clip: { x: 0, y: 0, width: 120, height: 90 } });
      const node = await create({ title: '片头台词', output: { text: '夜色将至' } });
      await go();
      await card(node.id).click({ position: { x: 20, y: 15 } });
      const input = page.locator('[data-reception-input]');
      const toggle = page.locator('[data-agent-panel-toggle]');
      if (await toggle.getAttribute('aria-pressed') !== 'true') await toggle.click();
      await expect(toggle).toHaveAttribute('aria-pressed', 'true');
      await page.locator('#canvas-reception').getByRole('button', { name: '+ 引用' }).click();
      await expect(page.getByRole('button', { name: /移除参考 片头台词/ })).toBeVisible();
      const identity = page.locator('#canvas-reception').getByRole('button', { name: /定位 片头台词/ });
      await expect(identity).toContainText('片头台词');
      await input.fill('原有指令不变');
      await page.locator('#canvas-reception input[type=file][accept="image/*,video/*,audio/*"]').first().setInputFiles(
        ['远景.png', '特写.png'].map(name => ({ name, mimeType: 'image/png', buffer: image })));
      const remove = (label: RegExp) => page.getByRole('button', { name: label });
      const first = remove(/移除附件 远景/);
      const last = remove(/移除附件 特写/);
      const ref = remove(/移除参考 片头台词/);
      for (const button of [ref, first, last]) {
        await expect(button).toBeVisible();
        await expect(button).toHaveCSS('opacity', '1');
        expect((await button.boundingBox())!.width).toBeGreaterThanOrEqual(24);
      }
      await expect(page.getByText('2 个已上传，待发送')).toBeVisible();
      await first.tap();
      await expect(first).toHaveCount(0);
      await expect(page.getByText('1 个已上传，待发送')).toBeVisible();
      await expect(last).toBeFocused();
      await last.press('Enter');
      await expect(page.getByText(/个已上传，待发送/)).toHaveCount(0);
      await expect(ref).toBeFocused();
      await ref.press('Space');
      await expect(ref).toHaveCount(0);
      await expect(input).toHaveValue('原有指令不变');
      await expect(input).toBeFocused();
    });
  });
}

test('Agent and canvas actions follow the active language', async ({ page, request }) => {
  const { go } = await seed(page, request);
  await go();
  for (const [locale, select, mark, voice, send] of [
    ['zh-TW', '選擇工具', '圈畫給 Agent', '語音輸入', '傳送'],
    ['en', 'Select', 'Mark for Agent', 'Voice input', 'Send'],
    ['zh-CN', '选择工具', '圈画给 Agent', '语音输入', '发送'],
  ]) {
    await page.evaluate(v => localStorage.setItem('lumen_locale', v), locale);
    await page.reload();
    await expect(page.locator('[data-creation-rail]').getByRole('button', { name: select, exact: true })).toBeVisible();
    const toggle = page.locator('[data-agent-panel-toggle]');
    if (await toggle.getAttribute('aria-pressed') !== 'true') await toggle.click();
    const drawer = page.locator('#canvas-reception');
    for (const name of [mark, voice, send])
      await expect(drawer.getByRole('button', { name, exact: true })).toBeVisible();
  }
});

test('a partial rail upload preserves the file error after the valid node appears', async ({ page, request }) => {
  const { go, route } = await seed(page, request);
  const image = await page.screenshot({ clip: { x: 0, y: 0, width: 120, height: 90 } });
  await go();
  const saved = page.waitForResponse(r => r.request().method() === 'POST' && r.url().endsWith(route + '/nodes'));
  await page.locator('[data-creation-rail] input[type=file]').setInputFiles([
    { name: 'unknown.bin', mimeType: 'application/octet-stream', buffer: Buffer.from('bad format') },
    { name: 'valid.png', mimeType: 'image/png', buffer: image },
  ]);
  expect((await saved).ok()).toBeTruthy();
  await expect(page.locator('.react-flow__node')).toHaveCount(1);
  await expect(page.locator('[data-global-toast]')).toContainText('unknown.bin');
});
