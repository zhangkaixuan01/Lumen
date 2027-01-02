import { test, expect } from '@playwright/test';
import { seed } from './seed';

for (const failure of ['upload-503', 'write-409', 'lost-upload', 'lost-write', 'creation', 'removed', 'revoked', 'new'] as const) {
  test('resume the original home import once after ' + failure, async ({ page, request }) => {
    const { me } = await seed(page, request);
    const creation = failure === 'creation';
    await page.route('**/settings/providers', r => r.fulfill({ json: { fields: {}, deepseek_enabled: true } }));
    const runs: string[][] = [];
    let uploads = 0, writes = 0, created = 0;
    let canvas = '';
    await page.route('**/canvases/*/runs', r => {
      if (r.request().method() !== 'POST') return r.continue();
      const payload = r.request().postDataJSON();
      expect(payload.home_import).toBe(true);
      expect(payload.thread_id).toBeTruthy();
      expect(payload.selected_node_ids).toEqual(payload.attachments.map((item: any) => item.node_id));
      runs.push(payload.selected_node_ids);
      return r.fulfill({ json: { run_id: 'fixture', status: 'queued' } });
    });
    page.on('request', r => {
      if (r.url().endsWith('/canvases') && r.method() === 'POST') created++;
    });
    await page.route('**/assets/upload', async route => {
      uploads++;
      if (uploads === 2) {
        if (['upload-503', 'removed', 'revoked', 'new'].includes(failure) || creation) return route.fulfill({ status: 503 });
        if (failure === 'lost-upload') {
          expect((await route.fetch()).ok()).toBeTruthy();
          return route.abort();
        }
      }
      return route.continue();
    });
    await page.route('**/canvases/*/nodes', async route => {
      if (route.request().method() !== 'POST') return route.continue();
      canvas ||= route.request().url().split('/').at(-2)!;
      writes++;
      if (writes === 2) {
        if (failure === 'write-409') return route.fulfill({ status: 409 });
        if (failure === 'lost-write') {
          expect((await route.fetch()).ok()).toBeTruthy();
          return route.abort();
        }
      }
      return route.continue();
    });

    await page.goto('/?home');
    const draft = page.locator('form textarea').first();
    await draft.fill('保留原稿');
    const file = { name: 'same.png', mimeType: 'image/png', buffer: await page.screenshot() };
    const other = { ...file, buffer: await draft.screenshot() };
    const files = [file, failure === 'write-409' ? file : other];
    const upload = () => page.locator('input[type=file]').first();
    await upload().setInputFiles(files);
    if (creation) await draft.press('Enter');
    else await page.getByRole('button', { name: '仅导入画布' }).click();
    await expect(page.getByText(/已保留首页草稿/).first()).toBeVisible();
    expect(runs).toHaveLength(0);
    await page.goBack();
    await expect(page.getByText('已导入 1/2')).toBeVisible();
    await expect(draft).toHaveValue('保留原稿');
    if (failure === 'removed' || failure === 'revoked') {
      const url = '/api/v1/canvases/' + canvas;
      const headers = { Authorization: 'Bearer ' + me.access_token };
      const saved = (await (await request.get(url, { headers })).json()).nodes;
      expect(saved).toHaveLength(1);
      if (failure === 'removed') {
        expect((await request.delete(url + '/nodes/' + saved[0].id, { headers })).ok()).toBeTruthy();
      } else {
        await page.route('**/canvases/' + canvas + '/bootstrap**', route => route.fulfill({ status: 403 }));
      }
      await page.getByRole('button', { name: /继续导入剩余/ }).click();
      await expect(page.getByText(/原画布或素材已变化/).first()).toBeVisible();
      expect([created, uploads, writes, runs.length]).toEqual([1, 2, 1, 0]);
      return;
    }
    if (failure === 'new') {
      await page.getByRole('button', { name: '结束上次导入' }).click();
      await expect(page.getByText('已导入 1/2')).toHaveCount(0);
      await page.getByRole('button', { name: '仅导入画布' }).click();
      await expect(page.locator('.react-flow__node')).toHaveCount(2);
      const old = await request.get('/api/v1/canvases/' + canvas, {
        headers: { Authorization: 'Bearer ' + me.access_token },
      });
      expect((await old.json()).nodes).toHaveLength(1);
      expect([created, uploads, writes, runs.length]).toEqual([2, 4, 3, 0]);
      return;
    }
    if (failure === 'lost-upload') {
      await page.reload();
      await expect(page.getByRole('alert').filter({hasText:'请重新添加附件'})).toBeVisible();
      await upload().setInputFiles([other, file]);
      await page.getByRole('button', { name: /继续导入剩余/ }).click();
      await expect(page.getByText(/请按原顺序/).first()).toBeVisible();
      expect(uploads).toBe(2);
      await page.reload();
      await upload().setInputFiles(files);
    }
    await page.getByRole('button', { name: /继续导入剩余|继续导入并发送/ }).evaluate((button: HTMLButtonElement) => {
      button.click();
      button.click();
    });
    await expect(page.locator('.react-flow__node')).toHaveCount(2);
    if (creation) await expect.poll(() => runs.length).toEqual(1);
    await page.reload();
    await expect(page.locator('.react-flow__node')).toHaveCount(2);
    const data = await request.get('/api/v1/canvases/' + canvas, {
      headers: { Authorization: 'Bearer ' + me.access_token },
    });
    const nodes = (await data.json()).nodes;
    expect(nodes).toHaveLength(2);
    expect(new Set(nodes.map((n: any) => n.output.asset_id)).size).toBe(2);
    expect(created).toBe(1);
    expect(uploads).toBe(failure === 'upload-503' || creation ? 3 : 2);
    expect(writes).toBe(failure === 'write-409' ? 3 : 2);
    expect(runs).toHaveLength(creation ? 1 : 0);
    if (creation) expect(new Set(runs[0])).toEqual(new Set(nodes.map((n: any) => n.id)));
  });
}

for (const outcome of ['refused', 'unknown']) {
  test('home submission recovery after ' + outcome + ' Agent response', async ({ page, request }) => {
    await seed(page, request);
    await page.route('**/settings/providers', r => r.fulfill({ json: { fields: {}, deepseek_enabled: true } }));
    let uploads = 0;
    const submissions: string[] = [];
    page.on('request', r => {
      if (r.url().endsWith('/assets/upload')) uploads++;
    });
    await page.route('**/canvases/*/runs', r => {
      const req = r.request();
      if (req.method() !== 'POST') return r.continue();
      const body = req.postDataJSON();
      submissions.push(JSON.stringify([req.url(), body.thread_id, body.selected_node_ids, body.media_tier]));
      if (submissions.length === 1) return outcome === 'refused'
        ? r.fulfill({ status: 409, json: { detail: '需要核对' } }) : r.abort();
      return r.fulfill({ json: { run_id: 'accepted', status: 'queued', thread_id: body.thread_id } });
    });
    await page.goto('/?home');
    const draft = page.locator('form textarea').first();
    await draft.fill('按原图起草');
    await page.locator('input[type=file]').first().setInputFiles({
      name: 'again.png', mimeType: 'image/png', buffer: await page.screenshot(),
    });
    await draft.press('Enter');
    await expect.poll(() => submissions.length).toBe(1);
    await expect(page.locator('.react-flow__node')).toHaveCount(1);
    if (outcome === 'refused') await expect(page.getByText(/需要核对/).first()).toBeVisible();
    else await expect(page.getByText(/提交结果待核对/).first()).toBeVisible();
    // The generic chat & banner retries omit the original import contract.
    await expect(page.getByRole('button', { name: /^(重试|重发)$/ })).toHaveCount(0);
    await page.goBack();
    await expect(page.getByText('已导入 1/1')).toBeVisible();
    const resume = page.getByRole('button', { name: '继续导入并发送' });
    if (outcome === 'refused') {
      await resume.click();
      await expect.poll(() => submissions.length).toBe(2);
      expect(submissions[1]).toEqual(submissions[0]);
    } else {
      await expect(resume).toHaveCount(0);
      await draft.press('Enter');
      await expect(page.getByText(/提交结果待核对/).first()).toBeVisible();
      expect(submissions).toHaveLength(1);
    }
    expect(uploads).toBe(1);
  });
}
