import { execFileSync } from 'node:child_process';
import { test, expect, type Page } from '@playwright/test';
import { testUsername } from './seed';

// Opt-in local benchmark. No external models or storage. Use a disposable DB as in playwright.config.
test.skip(process.env.LUMEN_BENCH !== '1', 'Large canvas benchmark');
for (const size of [120, 500, 1000, 2000]) {
  test('large canvas ' + size, async ({ page, request }) => {
    test.setTimeout(120_000);
    const signup = await request.post('/api/v1/auth/register', {
      data: {
        username: testUsername('bench'),
        nickname: '性能回归',
        password: 'sample-local-password',
      },
    });
    expect(signup.status()).toBe(201);
    const { access_token, user } = await signup.json();
    const headers = { Authorization: 'Bearer ' + access_token };
    const res = await request.post('/api/v1/canvases', {
      headers,
      data: { title: 'Bench ' + size },
    });
    const { id } = await res.json();
    execFileSync(
      '.venv/bin/python',
      [
        '-c',
        `
import asyncio, sys
from app.core.database import get_session_factory
from app.models.canvas import CanvasNode, CanvasEdge
async def seed():
    cid, count = sys.argv[1], int(sys.argv[2])
    async with get_session_factory()() as db:
        modes = ["image", "video", "audio", "text"] if count == 120 else ["text"]
        nodes = [CanvasNode(canvas_id=cid, node_type=modes[i%len(modes)], title="Bench"+str(i),
                    position_x=(i%40)*420, position_y=(i//40)*380,
                    config={"prompt":"demo"}, output={"text":"sample"} if modes[i%len(modes)] == "text" else {},
                    status="failed" if i == count-1 else "done") for i in range(count)]
        db.add_all(nodes)
        await db.flush()
        db.add_all([CanvasEdge(canvas_id=cid, source_node_id=nodes[i-1].id,
                    target_node_id=nodes[i].id) for i in range(1,count) if i%40])
        await db.commit()
asyncio.run(seed())
`,
        id,
        String(size),
      ],
      { cwd: '../backend' },
    );
    await page.addInitScript(
      ({ access_token, user }) => {
        localStorage.setItem('lumen_access_token', access_token);
        localStorage.setItem('lumen_auth_user', JSON.stringify(user));
        const w = window as any;
        w.peak = 0;
        w.stalls = [];
        new PerformanceObserver((list) =>
          w.stalls.push(...list.getEntries().map((e) => Math.round(e.duration))),
        ).observe({ type: 'longtask' });
        new MutationObserver(() => {
          w.peak = Math.max(w.peak, document.getElementsByClassName('react-flow__node').length);
        }).observe(document, { childList: true, subtree: true });
      },
      { access_token, user },
    );
    const errors: string[] = [];
    page.on('pageerror', (e) => {
      errors.push(e.message);
      console.log(e.message.slice(0, 160));
    });
    if (size === 120) {
      await page.setViewportSize({ width: 390, height: 844 });
      await page.emulateMedia({ reducedMotion: 'reduce' });
    }
    const start = Date.now();
    await page.goto('/#canvas/' + id);
    const cards = page.locator('.react-flow__node');
    await expect(cards.first()).toBeVisible({ timeout: 80000 });
    const first = Date.now() - start;
    await page.waitForTimeout(800);
    const info = await page.evaluate(() => ({
      peak: (window as any).peak,
      stalls: (window as any).stalls,
      transform: document.querySelector<HTMLElement>('.react-flow__viewport')?.style.transform,
    }));
    console.log({ size, first, visible: await cards.count(), ...info });
    const graphPaths = new Set(['/api/v1/canvases/' + id, '/api/v1/canvases/' + id + '/bootstrap']);
    const graphRequests: string[] = [];
    let switching = false;
    page.on('request', (req) => {
      if (!switching && req.method() === 'GET' && graphPaths.has(new URL(req.url()).pathname)) {
        graphRequests.push(req.url());
      }
    });
    if (size === 120) {
      await verifySearch(page, size);
      expect(graphRequests).toEqual([]);
      expect(errors).toEqual([]);
      return;
    }
    expect(info.peak).toBeLessThan(size);
    await expect(page.locator('.react-flow__edge').first()).toBeAttached();
    const flow = page.locator('.react-flow').first();
    const bounds = (await flow.boundingBox())!;
    const center = { x: bounds.x + bounds.width / 2, y: bounds.y + bounds.height / 2 };
    const point = await cards.evaluateAll((elements, center) => {
      const candidates = elements.map((el) => {
        const r = el.getBoundingClientRect();
        const x = r.x + r.width / 2,
          y = r.y + r.height / 2;
        return {
          id: el.getAttribute('data-id')!,
          x,
          y,
          left: r.x,
          top: r.y,
          distance: Math.hypot(x - center.x, y - center.y),
        };
      });
      return candidates.sort((a, b) => a.distance - b.distance)[0];
    }, center);
    const card = page.locator('.react-flow__node[data-id="' + point.id + '"]');
    const position = () => card.evaluate((el) => (el as HTMLElement).style.transform);
    const before = await position();
    const patch = () =>
      page.waitForResponse((r) => r.request().method() === 'PATCH' && r.url().includes('/nodes/'), {
        timeout: 10000,
      });
    const moved = patch();
    const tick = Date.now();
    await page.mouse.move(point.x, point.y);
    await page.mouse.down();
    await page.mouse.move(point.x + 20, point.y + 8, { steps: 8 });
    await page.mouse.up();
    expect((await moved).ok()).toBeTruthy();
    expect(await position()).not.toBe(before);
    const dragMs = Date.now() - tick;
    const undoStart = Date.now();
    const undone = patch();
    await page.keyboard.press('ControlOrMeta+z');
    expect((await undone).ok()).toBeTruthy();
    await expect.poll(position).toBe(before);
    const undoMs = Date.now() - undoStart;
    const marqueeStart = Date.now();
    await page.mouse.move(point.left - 8, point.top - 7);
    await page.mouse.down();
    await page.mouse.move(point.x + 95, point.y + 72, { steps: 6 });
    await page.mouse.up();
    await expect.poll(() => page.locator('.react-flow__node.selected').count()).toBeGreaterThan(1);
    const selectMs = Date.now() - marqueeStart;
    // The selection rectangle reports both node and selection drag callbacks.
    // A single gesture and its undo must each persist exactly one batch.
    const batches: number[] = [];
    page.on('request', (req) => {
      if (req.method() === 'PATCH' && req.url().endsWith('/nodes/batch')) {
        batches.push(req.postDataJSON().nodes.length);
      }
    });
    const box = (await page.locator('.react-flow__nodesselection-rect').boundingBox())!;
    const count = await page.locator('.react-flow__node.selected').count();
    const groupMoved = patch();
    await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
    await page.mouse.down();
    await page.mouse.move(box.x + box.width / 2 + 30, box.y + box.height / 2 + 10, { steps: 6 });
    await page.mouse.up();
    expect((await groupMoved).ok()).toBeTruthy();
    expect(await position()).not.toBe(before);
    const groupUndo = patch();
    await page.keyboard.press('ControlOrMeta+z');
    expect((await groupUndo).ok()).toBeTruthy();
    await expect.poll(position).toBe(before);
    const zoomStart = Date.now();
    await page.mouse.move(center.x, center.y);
    await page.keyboard.down('Control');
    await page.mouse.wheel(0, -120);
    await page.keyboard.up('Control');
    await expect
      .poll(() =>
        page.locator('.react-flow__viewport').evaluate((el) => (el as HTMLElement).style.transform),
      )
      .not.toBe(info.transform);
    console.log({ size, dragMs, undoMs, selectMs, zoomMs: Date.now() - zoomStart });
    expect(batches).toEqual([count, count]);
    expect(graphRequests).toEqual([]);
    if (size === 2000) {
      switching = true;
      const alternate = await request.post('/api/v1/canvases', { headers, data: { title: 'Alternate' } });
      const alternateId = (await alternate.json()).id;
      const other = await request.post('/api/v1/canvases/' + alternateId + '/nodes', {
        headers, data: { node_type: 'text', title: 'Alternate text', output: { text: 'Switch target' } },
      });
      const otherId = (await other.json()).id;
      const cdp = await page.context().newCDPSession(page);
      const rounds = Number(process.env.LUMEN_SWITCH_ROUNDS || 6);
      test.setTimeout(120_000 + rounds * 15_000);
      const origin = await page.evaluate(() => performance.timeOrigin);
      const metrics: { round: number; heapMiB: number; listeners: number; dom: number }[] = [];
      try {
        for (let round = 1; round <= rounds; round++) {
          await page.evaluate((cid) => { location.hash = 'canvas/' + cid; }, alternateId);
          await expect(page.locator('.react-flow__node[data-id="' + otherId + '"]')).toBeVisible();
          await expect(cards).toHaveCount(1);
          await page.evaluate((cid) => { location.hash = 'canvas/' + cid; }, id);
          await expect(page.locator('.react-flow__edge').first()).toBeAttached();
          await expect.poll(async () => cards.count()).toBeGreaterThan(1);
          expect(await cards.count()).toBeLessThan(size);
          if (round === 1 || round % 3 === 0 || round === rounds) {
            await page.waitForTimeout(400);
            await cdp.send('HeapProfiler.collectGarbage');
            const heap = await cdp.send('Runtime.getHeapUsage');
            const counters = await cdp.send('Memory.getDOMCounters');
            metrics.push({ round, heapMiB: Math.round(heap.usedSize / 1048576),
              listeners: counters.jsEventListeners, dom: counters.nodes });
          }
        }
        expect(await page.evaluate(() => performance.timeOrigin)).toBe(origin);
        console.log('canvas switches after GC', metrics);
      } finally {
        await cdp.detach();
        switching = false;
      }
    }
    await verifySearch(page, size);
    expect(graphRequests).toEqual([]);
    expect(errors).toEqual([]);
  });
}

async function verifySearch(page: Page, size: number) {
  await page.keyboard.press('ControlOrMeta+k');
  const panel = page.getByRole('dialog', { name: '搜索画布节点' });
  await expect(panel).toContainText(size + ' 项');
  // Record order comes from the canvas snapshot, not the fixture's insertion order.
  const current = panel.locator('button[aria-current="true"]');
  await expect(current).toHaveAttribute('data-index', '0');
  await expect(current).toBeInViewport();
  expect(await panel.getByText(/^Bench/).count()).toBeLessThan(30);
  const input = panel.getByRole('textbox');
  await input.press('ArrowUp');
  await expect(current).toHaveAttribute('data-index', String(size - 1));
  await expect(current).toBeInViewport();
  await input.press('ArrowDown');
  await expect(current).toHaveAttribute('data-index', '0');
  await expect(current).toBeInViewport();
  if (size === 120) {
    for (const name of ['音频', '视频', '图片', '文本']) {
      await panel.getByRole('button', { name, exact: true }).click();
      await expect(panel).toContainText('30 项');
    }
    await panel.getByRole('button', { name: '全部', exact: true }).click();
    await expect(panel).toContainText('120 项');
  }
  await panel.getByRole('button', { name: '失败', exact: true }).click();
  await expect(panel).toContainText('1 项');
  await expect(current).toContainText('Bench' + (size - 1));
  await input.fill('Bench' + (size - 1));
  const viewport = page.locator('.react-flow__viewport');
  const transform = () => viewport.evaluate((el) => (el as HTMLElement).style.transform);
  const origin = await transform();
  await page.evaluate(() => {
    (window as any).peak = document.getElementsByClassName('react-flow__node').length;
  });
  await input.press('Enter');
  await expect(page.locator('.react-flow__node.selected')).toContainText('Bench' + (size - 1));
  await expect.poll(transform).not.toBe(origin);
  // Sample the whole animation. A distant target can be selected before the camera settles.
  await page.waitForTimeout(520);
  await page.getByRole('button', { name: '返回刚才位置' }).click();
  await expect.poll(transform).toBe(origin);
  const peak = await page.evaluate(() => (window as any).peak as number);
  console.log({ size, navigationPeak: peak });
  expect(peak).toBeLessThan(Math.min(300, size));
}
